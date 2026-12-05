"""understanding_worker.py —— 唯一理解调度器（收敛设计 §4.3 / 阶段 2）。

边界：

- 进程内只有这一个 worker：有界队列、单线程、可停止；
- 输入是事件 + 证据帧；输出只写 description_versions 与理解状态；
- 绝不创建/推进/关闭事件，绝不写第二描述仓；
- 模型不可用、超时、输出不合法一律降级为 understanding 状态，
  基础事件、提醒与证据不受影响。
"""

from __future__ import annotations

import re
import hashlib
import json
import threading
import time

from .event_store import EventStore
from . import image_io
# 第 69 轮（条线 D）：v2 源帧身份标签（相机 + 采集批次 + 批次内序号）。
# 模块级导入：落库路径多处要用，函数内导入会漏一处就静默失效。
from .l1_material import frame_key_label_v2, frame_key_v2
from .slow_path import (L1Budget, build_l1_handoff, render_l2_for_prompt,
                        summarize_l2)


#: 默认提示词。实测两类真实错误，均在提示词层显式约束：
#:   1) 时间幻觉——同一室内场景被读成 1970 年与 2019 年两个互斥年份；
#:   2) 低分辨率编造——64x36 的图被描述成“有几个人物在活动”，而画面无人。
#: 提示词只约束“不要做什么”，不假装能提升模型能力。
# 提示词长度与否定式约束的**数量**会显著影响漏述率，实测（同一模型、
# 同一帧，画面里有一个明显的白色矩形）：
#   - 4 句带多处否定 → 回答"画面中没有可观察到的内容"（漏述）
#   - 3 句带两处否定 → 同样漏述
#   - 2 句、单处否定 → 正确描述出矩形
# 因此这里只保留**一个**否定约束，并把句式压到最短。防幻觉靠这一条
# 已经足够：真实场景帧与空画面的输出都正确。
DEFAULT_PROMPT = (
    "描述这张画面中可观察到的内容，用一句话。"
    "只写你能直接看到的东西，不要补充不存在的物体或编造时间。"
)

#: 低于该像素数（宽 x 高）的帧不送模型：实测这类输入容易产生编造描述。
MIN_FRAME_PIXELS = 640 * 360

#: 本地 InternVL 协议事实：Resize(448,448)=1 patch=256 token/图
#: （models.py `_understand_ordered` 的实测口径）。云端按服务商计费口径
#: 各异，不做假估算。
_LOCAL_IMAGE_TOKENS = 256


def _estimate_call_cost(prompt, frames, model_ref, *, crops=0):
    """单次模型调用的输入规模（**估算**，不是计量值）。

    - images / crops 精确计数；
    - text_tokens_est：字符启发式（CJK 一字约一线，其余四字符一线）；
    - image_tokens_est：本地 InternVL 协议常数 256/图；云端计费口径
      各家不同，记 None 不冒充（token_basis 注明估算口径）。
    """
    images = len(frames or ())
    text = str(prompt or "")
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    text_tokens = cjk + (len(text) - cjk + 3) // 4
    local = "internvl" in str(model_ref or "").lower() and not str(model_ref).startswith("cloud")
    return {
        "images": images,
        "crops": int(crops or 0),
        "text_tokens_est": int(text_tokens),
        "image_tokens_est": (_LOCAL_IMAGE_TOKENS * images) if local else None,
        "token_basis": ("internvl-448:256-per-image+cjk-char-heuristic"
                        if local
                        else "text-char-heuristic,image-tokens-unknown"),
    }


def _iou_xyxy(a, b):
    """两个像素框的交并比（xyxy）。"""
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _match_status_of(match, boxes, observations):
    """把统一匹配结果映射成落库状态词表（第 54 轮，第 56 轮收紧）。

    matched + 有框   -> confirmed
    matched + 无框   -> **unknown**（第 56 轮修正）
    unmatched        -> unmatched（有观察，但不是这一帧的）
    no_observations  -> unknown（事件内没有对象观察，不能声称确认无对象）
    unknown          -> unknown（没有源帧身份）

    为什么"matched 但无框"不能写 no_objects：没有框可能是这一帧确实没有
    对象，也可能是框数据缺失、解析失败或上游没给——**没有明确有效的负检
    证据**就不能声称"确认无对象"。任务要求缺框/坏数据/解析失败一律保持
    未知，事实、框与最终请求状态必须口径一致。
    """
    match = match or {}
    # 第 63 轮（项 7）：**前向携带不得写成 confirmed**。
    # 携带的框来自更早的一次真实检测，不是"当前时刻已确认的同帧观察"。
    # 库里要同时能看到 carried_forward 与真实陈旧度（match_delta_ms）。
    if match.get("rule") == "carry_forward_stale" or \
            match.get("carried_forward"):
        return "carried_forward" if boxes else "unknown"
    status = match.get("status")
    if status == "matched":
        return "confirmed" if boxes else "unknown"
    if status == "unmatched":
        return "unmatched"
    return "unknown"


def _row_values(row):
    """sqlite3.Row / dict 统一取值（Row 没有 .get）。"""
    if row is None:
        return {}
    if isinstance(row, dict):
        return row
    try:
        return {key: row[key] for key in row.keys()}
    except Exception:  # noqa: BLE001
        return {}


def _boxes_from_newest_frame(observations, frame, event, *, only_at=None):
    """取**某一整帧**的全部目标框。

    为什么不能按单条观察的 frame_id 筛：生产里 frame_id 形如
    "{camera}:obj:{track_id}:{now_ms}"，同一帧的每个目标各不相同。
    按它精确匹配只能命中一个目标，其余目标会被静默丢掉。

    判据：在同一 (camera_id, run_id) 内，按采样时刻归组；
    该组里所有目标观察的框一起返回。跨相机/跨运行批次绝不合并。

    only_at（第 52 轮新增，生产用法）：**只认这个采样时刻的整帧**。
      给了它就绝不退到"最新那一帧"——那会把别的时刻的框冒充成这一帧的。
      取不到即返回空，由调用方如实标未知。
      不给时才保持旧的"取最新整帧"行为（仅供尚未迁移的调用方）。

    取不到对应帧就返回空（如实未知），不借用其他事件或更早的观察。
    """
    from .l1_material import group_observations_by_frame

    # event 可能是 sqlite3.Row（_understand 里就是），没有 .get()。
    def _field(row, name):
        if row is None:
            return None
        try:
            return row[name]
        except (KeyError, IndexError, TypeError):
            return None

    camera_id = _field(event, "camera_id")
    run_id = _field(event, "run_id")
    scoped = []
    for observation in observations or ():
        if not isinstance(observation, dict):
            continue
        if camera_id is not None and observation.get("camera_id") not in (
                None, camera_id):
            continue
        if run_id is not None and observation.get("run_id") not in (
                None, run_id):
            continue
        scoped.append(observation)
    groups = group_observations_by_frame(scoped)
    if not groups:
        return [], [], []
    if only_at is not None:
        # 严格按源帧采样时刻取；容差与归组一致（0.02s 采样抖动）
        from .l1_material import FRAME_TIME_TOL_S
        matched = [(k, g) for k, g in groups
                   if abs(k[2] - float(only_at)) <= FRAME_TIME_TOL_S]
        if not matched:
            return [], [], []
        key, newest_group = matched[-1]
        return _boxes_from_observations(newest_group, frame,
                                        observed_at=key[2])
    key, newest_group = groups[-1]
    # 传**整帧**身份（相机/批次/采样时刻）：同一帧的多目标观察一起取，
    # 不按单条观察的 frame_id 精确匹配（那只会命中一个目标）。
    return _boxes_from_observations(newest_group, frame,
                                    observed_at=key[2])


def _attach_boxes_to_records(item, boxes, labels, confidences,
                              source, latest_frame, match_status=None,
                              match_info=None, box_kind=None):
    """把这一帧的框写回对应的 FrameFact 记录（第 52 轮）。

    为什么要写回：框是这个进程里从观察里取出来的，若不回填到记录，
    记录上的 boxes_px 恒为空，落库与审计就只能看到"有几帧"，
    看不到"每帧用了哪些框"。这也是任务要求的"不得只断言张数"。

    只写给**与取框帧相同**的那条记录（by 采样时刻），不批量套给所有帧。
    """
    if not isinstance(item, dict):
        return
    records = item.get("frame_facts") or ()
    if not records:
        return
    # 第 61 轮（C1）：框必须写给**取框那一帧**，不能一律写 records[-1]。
    # 增量提交里 material 预算会让最后一条记录未必是匹配上的那一帧；
    # 盲写 records[-1] 会把框套到另一帧上（后续 L2 仍报 skipped_no_boxes，
    # 而记录看上去"有框"，是最坏的一种错）。
    # 优先用统一匹配给出的 target_ms 定位；定位不到才退回末条（旧行为）。
    target = None
    _target_ms = None
    if isinstance(match_info, dict):
        _target_ms = match_info.get("target_ms")
    if _target_ms is not None:
        for _record in reversed(list(records)):
            _at = getattr(_record, "observed_at", None)
            if _at is None:
                continue
            try:
                if int(round(float(_at) * 1000.0)) == int(_target_ms):
                    target = _record
                    break
            except (TypeError, ValueError):
                continue
        if target is None:
            # 第 62 轮：前向携带（框来自更早的一次真实检测）时，
            # 落到**本批最后一帧**，并把来源如实标成 carried_forward；
            # 这不是"匹配到这一帧"，状态与来源都要能区分出来。
            if (isinstance(match_info, dict)
                    and match_info.get("rule") == "carry_forward_stale"):
                target = records[-1]
                if target is None:
                    return
            else:
                # 匹配到的帧不在本批记录里：不写任何记录（不猜）
                return
    else:
        target = records[-1]
    target_at = getattr(target, "observed_at", None)
    if target_at is None:
        return
    try:
        new_boxes = tuple(boxes or ())
        new_labels = tuple(labels or ())
        new_confs = tuple(confidences or ())
        # 第 77 轮（条线 C）：兜底帧的框是**随帧带来的**（box_source=
        # boxed_tail_pixels），而 handoff 取框只看本事件已关联的观察——
        # 对兜底帧常常取不到，于是这里用空元组把它覆盖成「有框帧没框」。
        # 后果实测过：p76 的 B 库 v3 落了 boxed_source=incremental 但
        # n_boxes=0，L2 仍 skipped_insufficient_input。
        # 只在这一帧**已有**框、并且这次取到的是空的时候保留原框；
        # 取到框时照常覆盖（worker 的观察是更新的事实）。
        _existing = tuple(getattr(target, "boxes_px", ()) or ())
        if (not new_boxes and _existing
                and getattr(target, "box_source", None)
                == "boxed_tail_pixels"):
            return
        # 第 79 轮：**保留框来源的可区分性**。
        # 关闭路径已经把兜底帧的像素框写进源帧（box_source=boxed_tail_pixels），
        # 但 handoff 取框若同时从观察取到了框，这里会把来源覆盖成 source_frame ——
        # 读库就再也看不出「这条框走过 boxed_tail 写入路径」（p78 终盘 v5 正是
        # 这个形状：seq=47 显示 source_frame）。
        # 这里把「原来源」记进 box_source_pre，并在覆盖时保留两者。
        _prev_source = getattr(target, "box_source", None)
        if _prev_source and _prev_source != (box_kind or source):
            target.box_source_pre = _prev_source
            _new_source = "%s+%s" % (_prev_source, box_kind or source)
        else:
            _new_source = box_kind or source
        target.boxes_px = new_boxes
        target.labels = new_labels
        target.confidences = new_confs
        target.box_source = _new_source
        # 第 54 轮：状态与匹配元信息**都来自那一次统一匹配**，
        # 不再在这里二次推断（否则事实与框会各自漂移到不同结论）。
        if match_status is not None:
            target.match_status = match_status
        elif new_boxes:
            target.match_status = "confirmed"
        if isinstance(match_info, dict):
            target.match_delta_ms = match_info.get("delta_ms")
            target.match_rule = match_info.get("rule")
            target.match_n_seen = match_info.get("n_seen")
            # 第 73 轮：前向沿用的判据来源必须落到帧记录上，
            # 否则只在内存 match 字典里，payload 里查不到（p72 的缺口）。
            target.carry_basis = match_info.get("carry_basis")
            target.carry_match_rule = match_info.get("carry_match_rule")
            target.carry_from_frame_seq = match_info.get(
                "carry_from_frame_seq")
        # facts 也用该帧自己的类别计数补齐（缺失时保持原样，不猜）
        if new_labels:
            counts = {}
            for label in new_labels:
                counts[label] = counts.get(label, 0) + 1
            target.facts = tuple("%s×%d" % (k, v)
                                 for k, v in sorted(counts.items()))
    except Exception:  # noqa: BLE001
        return


def _frame_quality_of(record):
    """取该帧的质量元数据（第 64 轮）。

    为什么必须进描述：亮度、红外切换、低照度此前只留在
    observations.payload 里。读**描述**的人（工作台、审计、复核）
    看不到这些，就无从判断这张图当时是什么成像条件。

    只透传已知键，缺失就是缺失（不编 0、不编 day）。
    """
    source = getattr(record, "quality", None)
    if not isinstance(source, dict):
        payload = getattr(record, "payload", None)
        source = payload if isinstance(payload, dict) else None
    if not isinstance(source, dict):
        return {}
    out = {}
    for key in ("luma", "brightness", "quality", "low_light",
                "ir_mode", "night"):
        if key in source:
            out[key] = source[key]
    return out


def _frame_status_of(record):
    """逐帧匹配状态（第 64 轮）：不允许留空。

    为什么：source_frames[].match_status 此前多数是 None（只有被选作
    取框源帧的那条带状态）。读 source_frames 的人会把 None 误读成
    "没判过"——状态词表必须在**逐帧**上完整。

    推断顺序全部来自已有事实，不新增判定规则：
      记录自带 match_status -> 用它；有框 -> confirmed；
      其余 -> unknown（没有有效负检证据，不能声称无对象）。
    """
    status = getattr(record, "match_status", None)
    if isinstance(status, str) and status:
        return status
    if getattr(record, "boxes_px", None):
        return "confirmed"
    return "unknown"

def _complete_source_frame(sf):
    """补全**已有源帧字典**分支的状态与质量（第 65 轮）。

    生产存在一条分支：item 没有 frame_facts，只有 source_frames（字典列表）。
    旧实现直接 dict(sf) 拷贝，于是 match_status 可能是 None、quality 可能缺失——
    读 source_frames 的人会把 None 误读成"没判过"，与走 frame_facts 的
    那条分支行为不一致。

    纪律：只补**缺失**字段，不改已有值（unmatched/carried_forward 必须原样保留）；
    质量统一成字典，没有就是空字典（不编造具体成像条件）。
    """
    if not isinstance(sf, dict):
        return None
    entry = dict(sf)
    status = entry.get("match_status")
    if not (isinstance(status, str) and status):
        boxes = entry.get("boxes") or entry.get("boxes_px") or ()
        entry["match_status"] = "confirmed" if boxes else "unknown"
    quality = entry.get("quality")
    entry["quality"] = dict(quality) if isinstance(quality, dict) else {}
    # 第 69 轮：v2 身份字段只透传，不在这里重算（重算会与生产侧分叉）。
    for _k in ("capture_batch", "frame_seq", "frame_key_v2"):
        if _k in sf and _k not in entry:
            entry[_k] = sf[_k]
    return entry


def _with_observation_frame_id(row):
    """把观察 payload 里的 v2 身份提升到行上（第 70 轮）。

    观察的 payload 是原始事实载体：采集侧把 capture_batch / frame_seq 写在
    那里（见 vus_adapter / convergence_detection）。匹配函数只吃扁平行，
    这里做一次**逐字搬运**，不重算、不补编号。
    """
    payload = row.get("payload")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload or "{}")
        except Exception:  # noqa: BLE001
            payload = None
    if isinstance(payload, dict):
        for key in ("capture_batch", "frame_seq"):
            if key in payload and key not in row:
                row[key] = payload[key]
    return row


def _selection_payload(item, frames):
    """把累计选材账目与最终源帧身份整理成落库字段（第 52 轮）。

    累计账目跨多次提交/合并累加，**不因重选清零**：
    历史上丢过关键证据，complete 就一直是 False。
    """
    payload = {}
    ledger = item.get("selection_ledger") if isinstance(item, dict) else None
    if ledger is not None:
        try:
            payload["selection"] = ledger.as_dict()
        except Exception:  # noqa: BLE001
            payload["selection"] = {"error": "ledger_serialize_failed"}
    records = item.get("frame_facts") if isinstance(item, dict) else None
    if records:
        # 第 62 轮：主落库路径也必须带框来源与匹配状态——否则"前向携带"
        # 的框在库里和"同帧匹配"看起来一模一样，无法区分。
        # 第 64 轮：逐帧 match_status 不得留空；质量元数据一并落库。
        payload["source_frames"] = [
            {"source_id": getattr(rec, "frame_id", None),
             "observed_at": getattr(rec, "observed_at", None),
             "camera_id": getattr(rec, "camera_id", None),
             "run_id": getattr(rec, "run_id", None),
             "facts": list(getattr(rec, "facts", ()) or ()),
             "n_boxes": len(getattr(rec, "boxes_px", ()) or ()),
             "labels": list(getattr(rec, "labels", ()) or ()),
             "box_source": getattr(rec, "box_source", None),
             # 第 79 轮：覆盖前的来源（两个构建器都要带）
             "box_source_pre": getattr(rec, "box_source_pre", None),
             # 第 78 轮：像素框本身也落库（两个 payload 构建器都要带，
             # 否则走 _selection_payload 的那条路径只剩计数、看不到框）。
             "boxes": [list(float(v) for v in box) for box in
                       (getattr(rec, "boxes_px", ()) or ())],
             "confidences_px": [float(c) for c in
                                (getattr(rec, "confidences", ()) or ())],
             "match_status": _frame_status_of(rec),
             "match_rule": getattr(rec, "match_rule", None),
             "match_delta_ms": getattr(rec, "match_delta_ms", None),
             "quality": _frame_quality_of(rec),
             # 第 69 轮：v2 身份（相机 + 采集批次 + 批次内序号）也落库；
             # v1 的 source_id 保留不删，迁移期两者并存便于对照。
             "capture_batch": getattr(rec, "capture_batch", None),
             "frame_seq": getattr(rec, "frame_seq", None),
             # 第 71 轮：序号来源（capture_explicit / ledger_lookup / none）
             "frame_seq_source": getattr(rec, "frame_seq_source", None),
             # 第 72 轮：源帧标识的种类。读库的人据此判断这个身份是不是
             # 真的按序号来的（legacy_time_v1 = 退回时间形式，不是收口）。
             "source_id_kind": getattr(rec, "source_id_kind", None),
             # 第 73 轮：流末结束帧的标记（None = 不是流末帧）
             "close_at_stream_end": getattr(rec, "close_at_stream_end", None),
             "close_source": getattr(rec, "close_source", None),
             "boxed_frame_objects": getattr(rec, "boxed_frame_objects", None),
             "boxed_source": getattr(rec, "boxed_source", None),
             # 第 73 轮（条线 D）：前向沿用的判据来源落库。非沿用帧为 None。
             "carry_basis": getattr(rec, "carry_basis", None),
             "carry_match_rule": getattr(rec, "carry_match_rule", None),
             "carry_from_frame_seq": getattr(rec, "carry_from_frame_seq",
                                          None),
             "frame_key_v2": (frame_key_label_v2(frame_key_v2(
                 getattr(rec, "camera_id", None),
                 getattr(rec, "capture_batch", None),
                 getattr(rec, "frame_seq", None)))
                 if getattr(rec, "frame_seq", None) is not None else None),
             "reason": getattr(rec, "reason", None)}
            for rec in records]
    else:
        sources = (item.get("source_frames")
                   if isinstance(item, dict) else None)
        if sources:
            # 第 65 轮：只拷源帧字典、没有帧事实时，也要补全状态与质量。
            payload["source_frames"] = [
                entry for entry in (_complete_source_frame(sf)
                                    for sf in sources)
                if entry is not None]
    # 第 53 轮：最终请求清单与落库映射。
    # source_frames 是**上游选材**；request 是**实际发给 provider 的图片**。
    # 两者必须分开：用了裁图的请求，若仍记为"全是原始全景"就对不上。
    manifest = (item.get("final_request")
                if isinstance(item, dict) else None)
    if manifest:
        payload["request"] = manifest
        # 逐项核对用：请求图片散列，与 provider 边界可比对
        payload["request_digests"] = [entry.get("sha256")
                                      for entry in manifest.get("images") or ()]
    return payload


def _evidence_meta(store, evidence_id):
    """按 evidence_id 取证据元信息（第 76 轮）。

    需要它是因为「请求侧像素散列」和「证据侧文件散列」基准不同，
    而 JPEG 有损、事后无法互推。把**编码前**的像素散列写进证据元信息，
    才能让读库的人真的核对出「这两张是同一张图」。
    查不到返回 {}（不猜）。
    """
    if not evidence_id:
        return {}
    try:
        row = store.conn.execute(
            "SELECT meta FROM evidence_meta WHERE evidence_id=?",
            (str(evidence_id),)).fetchone()
    except Exception:  # noqa: BLE001
        return {}
    if row is None:
        return {}
    try:
        raw = row["meta"]
    except (KeyError, IndexError):
        try:
            raw = row[0]
        except (KeyError, IndexError):
            return {}
    import json as _json
    if isinstance(raw, str) and raw.strip():
        try:
            raw = _json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _evidence_sha256(store, evidence_id):
    """按 evidence_id 查**落盘文件字节**的 sha256（第 76 轮）。

    为什么单独一个函数：evidence 表里的 sha256 是**文件字节**散列，而请求
    清单里的 sha256 是**解码后像素**散列，两者基准不同。要核对「这两个 sha
    为什么不一样」，就必须把两个基准分别取出来，而不是让其中一个空缺、
    让读库的人以为数据错了。查不到返回 None（不猜、不顶替）。
    """
    if not evidence_id:
        return None
    try:
        row = store.conn.execute(
            "SELECT sha256 FROM evidence WHERE evidence_id=?",
            (str(evidence_id),)).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    try:
        return row["sha256"]
    except (KeyError, IndexError):
        try:
            return row[0]
        except (KeyError, IndexError):
            return None


def _nearest_stale_match(match_fn, object_observations, *, camera_id,
                         run_id, before):
    """找**早于**本批源帧的最近一次对象观察（第 62 轮，前向携带用）。

    为什么需要：长事件里对象观察只落在早期某个时刻，后段增量在"当前时刻"
    没有观察。此前如实返回空，导致后几版增强长期 skipped_no_boxes——
    那是"只追加轮次、没有可用观察"。

    纪律（不允许变成猜）：
      - 只在**同一 camera/run 作用域**内取，跨相机/跨批次一律不取；
      - 必须**早于** `before`（更早的证据，不是未来数据）；
      - 取时间上**最近**的那一次，不做插值、不合并多个时刻；
      - 返回 (observed_at, match)，由调用方如实标注陈旧度。
      - 找不到返回 None（调用方继续如实为空）。
    """
    if before is None or not object_observations:
        return None

    # 第 72 轮（条线 D）：前向沿用**先按采集序号排序**（序号才是身份），
    # 只有候选中一条序号都没有时才退回按采样时刻比较，并把规则如实标成
    # carry_forward_stale_time —— 那是"时间在当键"的显式标注，不是收口。
    # 这样即便同毫秒两帧，也不会因为时间相等而挑错候选。
    def _scoped(observation):
        if not isinstance(observation, dict):
            return False
        if camera_id is not None and observation.get("camera_id") not in (
                None, camera_id):
            return False
        if run_id is not None and observation.get("run_id") not in (
                None, run_id):
            return False
        return True

    target_seq = None
    if isinstance(before, tuple):
        # 调用方可以直接给出目标帧的采集序号（(seq, at) 形式）。
        # 第 73 轮（第 3 处开口的连带修复）：这一分支必须在**任何**
        # float(before) 之前。旧写法先 float(元组) → TypeError → 直接
        # return None，于是调用方一旦给出 (seq, at)，整个前向沿用
        # **永远返回 None**：序号分支与 sample_time_only 分支都是死代码。
        # p72 的 carry_basis 在生产库里从未出现，根因就在这里。
        try:
            target_seq = int(before[0])
        except (TypeError, ValueError, IndexError):
            target_seq = None
        try:
            before_s = float(before[1])
        except (TypeError, ValueError, IndexError):
            return None
    else:
        try:
            before_s = float(before)
        except (TypeError, ValueError):
            return None

    sequenced = []
    timed = []
    for observation in object_observations:
        if not _scoped(observation):
            continue
        at = observation.get("observed_at")
        seq = observation.get("frame_seq")
        # 第 73 轮（条线 D）：只有在**目标帧自己有序号**时，序号比较
        # 才有意义（"更早"必须有上界）。目标帧没有序号时仍按时间比较，
        # 但结论会如实标成 sample_time_only。
        if seq is not None and target_seq is not None:
            try:
                seq_i = int(seq)
            except (TypeError, ValueError):
                seq_i = None
            if seq_i is not None and seq_i < target_seq:
                # 纪律不变：序号更早 **且**（有时刻时）时刻也必须更早。
                # 只比序号会让时钟倒退/错序的候选被当成"更早的证据"。
                if at is not None:
                    try:
                        if float(at) >= before_s:
                            continue
                    except (TypeError, ValueError):
                        pass
                sequenced.append((seq_i, at, observation))
        if at is None:
            continue
        try:
            at_s = float(at)
        except (TypeError, ValueError):
            continue
        if at_s >= before_s:
            continue            # 不取未来/同期，只取更早
        # 第 73 轮：时间分支也要留着**候选观察本身**——它的
        # capture_batch/frame_seq 要传给内层匹配（只留时刻就只能退 exact_ms）。
        timed.append((at_s, observation))

    # 第 73 轮（条线 D）：sample_time_only 的触发条件是**死的**：
    # 目标帧自己没有采集序号，或候选里一条序号都没有——此时序号排序
    # 无法回答"哪一次采集更早"，只能退回按采样时刻比较，并如实标
    # sample_time_only（绝不冒充按序号挑）。
    if sequenced:
        # 序号最大的那个 = 目标帧之前最近一次采集（与时间无关）。
        seq_i, at, observation = max(sequenced, key=lambda r: r[0])
        stale_seq = seq_i
        stale_at = at
        # 规则名保持既有契约 carry_forward_stale（下游与既有用例依赖它）；
        # 判据来源放进 carry_basis，读库时能分清"按序号挑"还是"只能按时间"。
        rule = "carry_forward_stale"
        basis = "frame_seq"
    elif timed:
        stale_at, observation = max(timed, key=lambda r: r[0])
        stale_seq = None
        rule = "carry_forward_stale"
        basis = "sample_time_only"
    else:
        return None

    # 第 73 轮（第 3 处开口）：把**候选观察自己的** v2 身份传给统一匹配。
    # p72 这里只传 observed_at，于是内层匹配回落成 exact_ms —— 明明是
    # 按序号挑中的候选，落库 match_rule 却显示"在靠时间"。候选观察来自
    # _observations_of，payload 里的 capture_batch/frame_seq 已提升到行上。
    _cand_batch = (observation.get("capture_batch")
                   if isinstance(observation, dict) else None)
    _cand_seq = (observation.get("frame_seq")
                 if isinstance(observation, dict) else None)
    try:
        match = match_fn(object_observations, camera_id=camera_id,
                         run_id=run_id, observed_at=stale_at,
                         capture_batch=_cand_batch, frame_seq=_cand_seq)
    except TypeError:
        # 只接受旧签名的 match_fn（调用方注入的桩）：退回旧调用一次；
        # 内层其它 TypeError 会在这里再抛出，不会被吞掉。
        match = match_fn(object_observations, camera_id=camera_id,
                         run_id=run_id, observed_at=stale_at)
    if match.get("status") != "matched":
        return None
    # 第 73 轮：把判据来源与**内层**规则一并放进返回的 match 字典。
    # 这样它随 match_info 一路到帧记录与 payload，不需要在别处再补一行；
    # 读库时能区分「按序号挑的候选、内层也按序号匹配」与「只能按时间」。
    match = dict(match or {})
    match["carry_basis"] = basis
    match["carry_match_rule"] = match.get("rule")
    if stale_seq is not None:
        match["carry_from_frame_seq"] = int(stale_seq)
    return stale_at, match, stale_seq, rule, basis

def _boxes_for_handoff(item, observations, frame, event):
    """按**源帧**取框（第 52 轮）。

    为什么删掉旧的 _boxes_for_call：它有两个分支都调用"取最新整帧"，
    却分别标成 frame_time / latest_frame —— 时间其实没有匹配上也标成
    frame_time，等于把猜测说成事实。任务明令移除这种用法。

    现在的判据只有一条：**这一帧有源帧身份（真实采样时刻）就按它取**，
    取不到就如实为空，不再退到"数据库里最新那一帧"充当当前画面。

    返回 (boxes, labels, confidences, source)：
      "source_frame" —— 用源帧自身的采样时刻匹配到的整帧观察；
      "none" —— 没有源帧身份，或该帧没有对应观察（如实为空）。
    """
    # 源帧身份来自生产入口写进 item 的逐帧记录
    records = item.get("frame_facts") if isinstance(item, dict) else None
    source_at = None
    target = records[-1] if records else None
    if target is not None:
        source_at = getattr(target, "observed_at", None)
    if source_at is None:
        # 没有源帧身份：不猜，直接如实为空
        return [], [], [], "none", None, "unknown"

    # 第 59 轮：交接保留的是**材料预算**（帧可能多于最终发送的），
    # 盲取最后一条记录会把"最新一帧"当成取框源帧；而对象观察只属于
    # 某一个采样时刻，最新帧常常没有观察 → 框为空 → L2 被误判成
    # skipped_no_boxes（真实回归，实测 6 次里 5 次）。
    # 改为按**新到旧**逐个试统一匹配，取第一个真正匹配上的那一帧；
    # 判定仍只来自 `match_source_frame`，不引入第二套规则。
    from .l1_material import match_source_frame as _match_sf
    event_values = _row_values(event)
    camera_id = event_values.get("camera_id")
    run_id = event_values.get("run_id")
    object_observations = [
        observation for observation in (observations or ())
        if isinstance(observation, dict)
        and observation.get("kind") == "object"]
    _chosen = None
    _chosen_record = None
    _chosen_match = None
    for _record in reversed(list(records or ())):
        _at = getattr(_record, "observed_at", None)
        # 第 70 轮：优先用 v2 身份（相机+采集批次+批次内序号）匹配，
        # 时间只在任一侧没有序号时作为显式回退。
        _m = _match_sf(object_observations, camera_id=camera_id,
                       run_id=run_id, observed_at=_at,
                       capture_batch=getattr(_record, "capture_batch", None),
                       frame_seq=getattr(_record, "frame_seq", None))
        if _m["status"] == "matched":
            _chosen, _chosen_record, _chosen_match = _at, _record, _m
            break
    if _chosen is None:
        # 第 62 轮：本批帧都**没有**自己的对象观察（长事件后段增量常见：
        # 对象观察只落在事件早期某个时刻）。此前这里如实返回空，于是后几
        # 版增强长期是 skipped_no_boxes——"只追加轮次、没有可用观察"。
        #
        # 现在允许**前向携带**，但必须诚实标注，绝不冒充同帧：
        #   - 只在事件作用域内（同一 camera/run）找**最近的一次**对象观察；
        #   - 必须早于本批源帧（stale_delta_ms > 0，即"更早的证据"）；
        #   - 携带命中时 box_kind 记为带陈旧度的来源，而不是 source_frame；
        #   - 本批帧自己有时刻匹配时永远优先（上面的循环已经先跑）。
        # 这样 L2 拿到的是"该事件最近一次有效检测"，而不是空。
        # 第 72 轮：把目标帧的采集序号一并给前向沿用，让它能**按序号**
        # 挑"更早的那一次采集"，而不是靠采样时刻比较（同毫秒会挑错）。
        _stale = _nearest_stale_match(
            _match_sf, object_observations,
            camera_id=camera_id, run_id=run_id,
            before=((getattr(target, "frame_seq", None), source_at)
                    if getattr(target, "frame_seq", None) is not None
                    else source_at))
        if _stale is None:
            # 第 71 轮：这条路的结论是「这一采集帧上没有对象观察」。
            # 它必须仍然按 **v2 身份** 判定并标 exact_frame_seq（即使
            # unmatched），否则落库会显示 exact_ms —— 看起来像还在靠时间
            # 匹配，实际是这条回退没带 v2 参数（p70 的真实缺陷）。
            _last = _match_sf(
                object_observations, camera_id=camera_id,
                run_id=run_id, observed_at=source_at,
                capture_batch=getattr(target, "capture_batch", None),
                frame_seq=getattr(target, "frame_seq", None))
            return [], [], [], "none", _last, "none"
        (_stale_at, _stale_match, _stale_seq, _stale_rule,
         _stale_basis) = _stale
        _stale_boxes, _stale_labels, _stale_confs = _boxes_from_observations(
            _stale_match["observations"], frame)
        if not _stale_boxes:
            return [], [], [], "none", _stale_match, "none"
        _info = dict(_stale_match)
        _info["stale_from_ms"] = int(round(float(_stale_at) * 1000.0))
        if _stale_seq is not None:
            # 按序号挑的：给出被沿用帧的真实序号，读库能核对是哪一帧。
            _info["carry_from_frame_seq"] = int(_stale_seq)
        if _stale_at is not None:
            _info["stale_delta_ms"] = int(round(
                (float(source_at) - float(_stale_at)) * 1000.0))
        _info["rule"] = _stale_rule
        # 判据来源（第 72 轮）：frame_seq = 按采集序号挑的更早一次采集；
        # sample_time_only = 候选里一条序号都没有，退回按采样时刻（显式标注，
        # 不是收口）。规则名沿用既有契约 carry_forward_stale。
        _info["carry_basis"] = _stale_basis
        # 对**本帧**而言，证据的真实距离就是陈旧度（不是 0）。
        # 把 delta_ms 也改成它，记录里的 match_delta_ms 才是诚实的；
        # 否则库里会显示"距离 0"——那正好是把携带说成了同帧。
        _info["delta_ms"] = _info.get("stale_delta_ms")
        return (_stale_boxes, _stale_labels, _stale_confs,
                "carried_forward", _info, "carried_forward")
    source_at = _chosen
    target = _chosen_record

    # 第 54 轮：框与事实共用**同一次**统一匹配（含相机/批次作用域过滤）。
    # 只参与**对象**观察：motion 观察与框/对象事实无关，混进来会让
    # "同一时刻有 motion" 被误判成"这一帧有对象证据"（实测）。
    from .l1_material import match_source_frame
    event_values = _row_values(event)
    camera_id = event_values.get("camera_id")
    run_id = event_values.get("run_id")
    object_observations = [
        observation for observation in (observations or ())
        if isinstance(observation, dict)
        and observation.get("kind") == "object"]
    # 第 70 轮：这里也必须带上**同一个** v2 身份，否则上面选了 v2、
    # 下面又退回按时间匹配，落库的 match_rule 就会显示 exact_ms——
    # 看起来像"仍在靠时间"，实际是这里漏传（实测就是如此）。
    match = match_source_frame(
        object_observations, camera_id=camera_id,
        run_id=run_id, observed_at=source_at,
        capture_batch=getattr(target, "capture_batch", None),
        frame_seq=getattr(target, "frame_seq", None))
    if match["status"] != "matched":
        # 没有唯一对应：如实空，不借用邻近帧
        return [], [], [], "none", match, "none"
    boxes, labels, confs = _boxes_from_observations(
        match["observations"], frame)
    if not boxes:
        # 匹配到了这一帧，但该帧没有框：状态仍如实回报 matched
        return [], [], [], "source_frame", match, "none"
    return boxes, labels, confs, "source_frame", match, "source_frame"

def _observations_for_frame(observations, frame_id=None, observed_at=None,
                            *, tol_s=0.05):
    """只保留**属于目标帧**的观察（第 50 轮）。

    此前把事件内所有观察的框按 object_ref 归并成一个代表框，
    等于把旧帧的框无条件配给最新画面：对象移动后框还停在原位。

    判据（从严到宽，命中即用）：
      1. 给了 observed_at：按时间容差匹配**整帧**的所有目标观察
         （生产里 frame_id 是按目标的，同一帧多目标各不相同，
          所以整帧归属以采样时刻为准）；
      2. 只有 frame_id：精确相同（单目标场景仍可用）；
      3. 两者都没有：**无法判定归属**，一律排除（不猜）。
    返回空表示"该帧没有对应事实"——调用方应如实标未知，
    不得借用其他帧补齐。
    """
    if not observations:
        return []
    matched = []
    # 第 51 轮：采样时刻优先。生产里 frame_id 是"{cam}:obj:{track}:{ms}"，
    # 同一帧每个目标各不相同；若帧身份给了时间，就按时间收齐该帧全部目标。
    if observed_at is not None:
        for observation in observations:
            if not isinstance(observation, dict):
                continue
            obs_at = observation.get("observed_at")
            if obs_at is None:
                continue
            try:
                if abs(float(obs_at) - float(observed_at)) <= tol_s:
                    matched.append(observation)
            except (TypeError, ValueError):
                continue
        return matched
    for observation in observations:
        if not isinstance(observation, dict):
            continue
        obs_frame = observation.get("frame_id")
        if frame_id is not None and obs_frame is not None:
            if str(obs_frame) == str(frame_id):
                matched.append(observation)
            continue
        # 没有 frame_id 可比：退到采样时间
        obs_at = observation.get("observed_at")
        if observed_at is not None and obs_at is not None:
            try:
                if abs(float(obs_at) - float(observed_at)) <= tol_s:
                    matched.append(observation)
            except (TypeError, ValueError):
                continue
    return matched


def _handoff_material(item, frames, facts, budget, event_id, event):
    """取 handoff 的材料：**帧与记录一起返回**，不让身份在中途断掉。

    第 53 轮改动：
      - 返回 (frames, records, report)，调用方把 report 并入
        item["selection_ledger"] 做累计；
      - **不再读写类级 _last_selection_report**（多事件并发会互相覆盖，
        且类级中转会让"账目到底属于谁"变得不可判定）；
      - records 与 frames 等长同序，逐帧带身份/时间/框/事实/匹配状态，
        随后进 handoff.frame_records，最终进请求清单。
    """
    records = list(item.get("frame_facts") or ())
    # 第 59 轮：交接阶段保留**材料预算**（比发送预算宽），把"最终送哪几帧"
    # 留给 L3 末端重选裁决。否则这里先裁到 max_frames，末端重选再按同一个
    # max_frames 选一次必然无淘汰——重选记账永远走不到，是死代码。
    _material_limit = max(1, int(getattr(budget, "material_frames",
                                  budget.max_frames) or budget.max_frames))
    if records:
        kept, report = UnderstandingWorker._select_frame_facts(
            records, [], limit=_material_limit,
            stage=item.get("stage", "onset"), keep_report=True)
        return ([record.frame for record in kept], list(kept), report)
    # 没有逐帧记录（旧调用方）：退回按转折选帧，但**身份如实未知**
    picked = UnderstandingWorker._select_frames(
        list(frames), [],
        limit=_material_limit,
        facts=tuple(facts or ()),
        motions=(list(item.get("motions") or ()) or None),
        stage=item.get("stage", "onset"))
    from .l1_material import FrameFact
    fallback_records = [FrameFact(frame) for frame in picked]
    return (picked, fallback_records,
            {"budget": _material_limit, "n_seen": len(picked),
             "n_kept": len(picked), "dropped": [], "complete": None,
             "source": "no_frame_records"})

def _boxes_from_observations(observations, frame, *, iou_threshold=0.45,
                             frame_id=None, observed_at=None):
    """从观察取像素框/标签/置信度；无帧或无观察返回空。

    归一化 bbox 转像素需要帧尺寸；没有帧时返回空，绝不用猜的尺寸。

    **"画面里有几个目标"以 object_ref 为准（架构语义）**：
    检测观察逐条带 object_ref —— 那是 L1 给出的稳定跟踪身份，同一个 ref
    在连续帧里重复出现就是同一个人。此前把所有观察的框一律累加，8 帧里
    的同一个人变成 8 个目标送进关系推理，于是在只有一个人的画面里也输出
    "两人之间像是…"。按 ref 归并后，每个身份只留一个代表框（取置信度
    最高的一次检出）。

    VUS 运动观察没有 object_ref（运动框不是目标身份，只是"这块画面动了"）：
    它们只在**没有检测到目标**时作为"未知目标"参与，提供运动位置但不冒充
    人的检测；一旦该区域已有检测身份，运动框并入那个身份而不另算一个人。
    """
    boxes = []
    labels = []
    confidences = []
    if frame is None:
        return boxes, labels, confidences
    # 第 50 轮：先按帧过滤观察。只保留属于该帧的事实；
    # 过滤后为空就说明"这一帧没有对应事实"，返回空由调用方标未知，
    # 绝不用其它帧的框补齐。
    if frame_id is not None or observed_at is not None:
        observations = _observations_for_frame(
            observations, frame_id, observed_at)
    try:
        height, width = frame.shape[:2]
    except (AttributeError, TypeError, ValueError):
        return boxes, labels, confidences

    detections = {}          # object_ref → (box, label, conf)
    motions = []             # 无身份的 VUS 运动框
    anonymous = []           # 无 ref 的检测框（极端兜底）

    for observation in observations or ():
        if not isinstance(observation, dict):
            continue
        raw = observation.get("payload")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                continue
        if not isinstance(raw, dict):
            continue
        ref = observation.get("object_ref")
        box = raw.get("bbox")
        if isinstance(box, (list, tuple)) and len(box) == 4:
            try:
                x, y, w, h = (float(v) for v in box)
            except (TypeError, ValueError):
                continue
            pixel_box = [x * width, y * height, (x + w) * width,
                         (y + h) * height]
            label = str(raw.get("cls") or "object")
            try:
                confidence = float(raw.get("conf") or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            if ref:
                previous = detections.get(ref)
                if previous is None or confidence > previous[2]:
                    detections[ref] = (pixel_box, label, confidence)
            else:
                anonymous.append((pixel_box, label, confidence))
            continue
        motion_boxes = raw.get("boxes")
        fast_size = raw.get("fast_size")
        if not isinstance(motion_boxes, (list, tuple)) or not fast_size:
            continue
        try:
            small_w, small_h = float(fast_size[0]), float(fast_size[1])
        except (TypeError, ValueError, IndexError):
            continue
        if small_w <= 0 or small_h <= 0:
            continue
        scale_x, scale_y = width / small_w, height / small_h
        for entry in motion_boxes:
            if not isinstance(entry, (list, tuple)) or len(entry) != 4:
                continue
            try:
                bx, by, bw, bh = (float(v) for v in entry)
            except (TypeError, ValueError):
                continue
            motions.append([bx * scale_x, by * scale_y,
                            (bx + bw) * scale_x, (by + bh) * scale_y])

    # 1) 每个检测身份一个代表框（同类别的匿名框按 IoU 并入）。
    kept = list(detections.values()) + anonymous
    kept.sort(key=lambda item: -item[2])
    for pixel_box, label, confidence in kept:
        merged = False
        for index, (kept_box, kept_label, kept_conf) in enumerate(
                zip(boxes, labels, confidences)):
            if _iou_xyxy(pixel_box, kept_box) >= iou_threshold:
                merged = True
                if kept_label == "unknown" and label != "unknown":
                    labels[index] = label
                    confidences[index] = max(kept_conf, confidence)
                break
        if merged:
            continue
        boxes.append(pixel_box)
        labels.append(label)
        confidences.append(confidence)

    # 2) 运动框：只有**没有落在任何已识别目标上**时才作为未知目标加入，
    #    否则它是同一个人在动，再算一个就变成"两个人"。
    for motion_box in motions:
        if any(_iou_xyxy(motion_box, kept_box) >= iou_threshold
               for kept_box in boxes):
            continue
        boxes.append(motion_box)
        labels.append("unknown")
        confidences.append(0.0)
    return boxes, labels, confidences


class _PriorityItem:
    """优先队列条目：价值高的先出队，同价值按提交顺序（FIFO）。"""

    __slots__ = ("value", "seq", "item")

    def __init__(self, value, seq, item):
        self.value = value
        self.seq = seq
        self.item = item

    def __lt__(self, other):
        # 价值降序（越大越先出），同价值时序号小的先出。
        if self.value != other.value:
            return self.value > other.value
        return self.seq < other.seq


class _ValueQueue:
    """有界优先队列：满了按价值淘汰，而不是无差别丢弃新任务。

    Python 自带 PriorityQueue 无法在"满"时比较并挤出，这里用列表 + 锁
    实现一个有界优先队列：入队时若已满且新条目价值更高，挤掉最低价值者。
    """

    def __init__(self, maxsize):
        self.maxsize = int(maxsize)
        self._items = []
        self._lock = threading.Lock()
        self._seq = 0
        self._cond = threading.Condition(self._lock)

    def _sort_locked(self):
        self._items.sort()

    def put(self, value, item):
        """入队；返回 (accepted, evicted_item)。满了且新价值不更高则不接受。"""
        with self._cond:
            entry = _PriorityItem(value, self._seq, item)
            self._seq += 1
            evicted = None
            if len(self._items) >= self.maxsize:
                self._sort_locked()
                worst = self._items[-1]
                if worst.value >= value:
                    return False, None
                evicted = self._items.pop().item
            self._items.append(entry)
            self._sort_locked()
            self._cond.notify()
            return True, evicted

    def get(self, timeout=None):
        """出队最高价值条目；超时返回 None。"""
        with self._cond:
            if not self._items:
                self._cond.wait(timeout)
            if not self._items:
                return None
            self._sort_locked()
            return self._items.pop(0).item

    def qsize(self):
        with self._lock:
            return len(self._items)

    def snapshot(self):
        """当前在队条目（按出队顺序），供淘汰诊断使用。"""
        with self._lock:
            self._sort_locked()
            return [entry.item for entry in self._items]

def _failure_detail(exc):
    """把异常压成可入库的短原因；只保留安全字符，绝不带入路径或凭据。"""
    name = type(exc).__name__
    text = str(exc) or ""
    # 只允许字母数字与 _ : - . = 空格，其余一律丢弃。
    clean = "".join(ch for ch in text
                    if ch.isalnum() or ch in "_:-.= ")[:120].strip()
    return ("%s:%s" % (name, clean)) if clean else name


def _render_gaps_for_prompt(ledger):
    """把 L1 账目里的**覆盖缺口**渲染成给 L3 的明确约束（第 67 轮）。

    设计早就要求"缺口没有传到理解侧时不得给出确定结论"，但此前实现
    **完全没有**把 gaps 传给模型：`L3_PROMPT` 只有一句"看不清就说看不清"，
    不越界纯靠模型自己保守。模型没有上下文时无从知道"这几帧之间我们丢了东西"。

    这里只做两件事：把缺口事实说清楚，并要求对受影响结论标注不确定。
    不注入任何结论、不替模型判断画面内容。

    返回 "" 表示没有缺口（不改变提示词，避免无谓的 token 与语义漂移）。
    """
    if ledger is None:
        return ""
    # 调用方可能给**账目对象**（SelectionLedger）也可能给**已序列化的 dict**：
    # 两处都真实存在（item["selection_ledger"] 是对象；落库后读回是 dict）。
    # 只认一种就会静默失效——这正是第一版没生效的原因。
    try:
        if isinstance(ledger, dict):
            gaps = list(ledger.get("gaps") or ())
        else:
            gaps = list(getattr(ledger, "gaps", None) or ())
    except (TypeError, AttributeError):
        return ""
    if not gaps:
        return ""
    kinds = []
    for gap in gaps:
        kind = (gap.get("kind") if isinstance(gap, dict)
                else getattr(gap, "kind", None))
        if kind and kind not in kinds:
            kinds.append(str(kind))
    if not kinds:
        return ""
    detail = "、".join(kinds)
    return ("\n【覆盖缺口，必须遵守】本次材料存在缺口（%s）："
            "这几帧之间可能有未被采集的画面。凡涉及连续性、去向、数量变化的结论，"
            "一律标注为不确定，写明\"因存在覆盖缺口无法确认\"；"
            "不要对\"谁拿走了什么\"这类归因给出确定结论。" % (detail,))


#: 「确定结论」措辞表：出现即视为**对事实下了断言**（不是"可能/似乎"这类推测）。
#: 这是观察清单，不是语义判决——只在**有覆盖缺口**时用于拦截。
#: 口径（第 69 轮按真实句子校准）：
#:   - 收「动作 + 对象」的组合（拿走了/打开门/撬开…）；
#:   - 收**行为断言**（忙碌/翻找/搬运/拆卸）——这是本轮任务书点名的样本：
#:     成本 B 库事件 66d1b25e... v1 正文写「忙碌」、有 detection_gated、未拦；
#:     在没有完整画面的情况下断言"人在忙碌"同样没有证据基础。
#:   - 不收静态状态（门是关上的/一扇红色的门）——那是描述不是断言；
#:   - 不收含糊措辞（似乎/看不清）——那是模型自己已标注不确定。
#:   - 第 70 轮补记「破坏了」的归属（词表边界上唯一需要交代的词）：
#:     「破坏了」是**已发生动作 + 对象**的行为断言，不是静态状态词——
#:       · 应拦的真实句子：「嫌疑人破坏了门锁后进入室内。」
#:         缺口下的「破坏了」断言的是一个本时段发生过的破坏行为，而缺口
#:         恰恰意味着这段时间的画面没采全，该行为没有证据基础；
#:       · 不应拦的对照：「门锁是坏的，门是关上的。」——那是**当前可见
#:         状态**，不主张任何已发生动作；
#:       · 已知过拦边界（如实记录，不当成语义正确）：「门锁看起来被破坏
#:         了」这类含糊句仍会命中——词表是子串匹配，不做语义判决。取舍
#:         是：宁可多拦一次让人看到缺口声明，也不放过无证据的破坏断言。
#:     结论：保留「破坏了」。撤回它等于允许缺口下断言「有人破坏过设施」，
#:     那正是本机制要拦的同一类越界。
#:   - 第 71 轮复核：**仍不收紧**。可行的收紧只有一种——把「看起来/似乎/
#:     可能/像」这类自述含糊行按已标注不确定剔除；但那会改变上面这条已接受
#:     的取舍（「门锁看起来被破坏了」会从过拦变成放行），且需先做语义判断，
#:     不是词表边界能承担的。因此只登记、不改词表；过拦作为开放项写进
#:     work/p71-gap-guarantee.json，测试里固定该过拦存在。
_DEFINITE_CONCLUSION_TERMS = (
    u"拿走了", u"偷走", u"盗走", u"抢走", u"撬开", u"撬门", u"破门",
    u"闯入", u"潜入", u"翻越", u"进入室内", u"已经离开", u"正在搬走",
    u"搬走", u"打开门", u"打开了门", u"推开门", u"撞开门",
    u"忙碌", u"翻找", u"正在搬运", u"拆卸", u"破坏了",
)


def _strip_uncertainty_field(text):
    """去掉「不确定：」那一行后的文本（用于在全文上做断言扫描）。

    为什么必须剔除：该字段正是模型声明"我不知道什么"的地方。
    里面出现「不确定是否有人拿走了」是**已经标注过的含糊**，
    把它当确定结论去拦，就是把模型的诚实当成越界。
    """
    if not isinstance(text, str):
        return ""
    kept = [line for line in text.splitlines()
            if not line.strip().startswith(u"不确定")]
    return chr(10).join(kept)


def _definite_conclusions(text):
    """返回文本里出现的"确定结论"措辞（可能为空列表）。

    只在**有覆盖缺口**的事件上使用：缺口意味着那段时间的画面没采全，
    此时对"谁做了什么"下断言没有证据基础。没有缺口时不调用。
    """
    if not isinstance(text, str):
        return []
    return [term for term in _DEFINITE_CONCLUSION_TERMS if term in text]


def _definite_in_model_output(model_text, stored_text=None):
    """在**完整模型全文**上扫描断言（剔除「不确定」字段），必要时回落到落库文本。

    第 69 轮修正：此前只在 `text` 上扫——而 `text` 是**结构化抽取后的 description**，
    抽取会把「不确定」「关注」「依据」等字段整行丢掉。于是：
      * 模型在「依据」里写"人正在翻找"这类断言 → 抽取后看不见 → 漏拦；
      * 也无法判断"模型是否已经在不确定字段里自报含糊" → 可能误拦。
    现在：判定看全文（剔除不确定字段），改写仍只落在要入库的文本上。
    """
    for candidate in (model_text, stored_text):
        if not candidate:
            continue
        terms = _definite_conclusions(_strip_uncertainty_field(candidate))
        if terms:
            return terms
    return []


def _block_definite_under_gap(text, gap_note, *, model_text=None):
    """有缺口时，在**写入前**拦住确定结论（第 68/69 轮）。

    为什么必须落在写入侧：只把约束写进提示词、落库前不拦截，
    只是"请模型别这么说"——那不是系统保证。模型仍可能给出
    「某人拿走了包裹」，而读库的人无从分辨这条有没有证据基础。

    做法是**最小改写**，不伪造也不删除模型原文：
      1) 保留模型写的描述，但在其后追加一句明确的缺口声明；
      2) 返回命中词表，供落库字段与 kind 覆盖使用。

    model_text 给定时，断言判定在**全文**上做（见 _definite_in_model_output）。
    """
    terms = _definite_in_model_output(model_text, text)
    if not terms or not gap_note:
        return text, terms
    if u"因覆盖缺口无法确认" in text:
        return text, terms
    note = (u"\n（因覆盖缺口无法确认：本段材料缺 %s，上文涉及的动作/去向未经完整画面支持。）"
            % (u"、".join(terms),))
    return text + note, terms


def _guard_under_gap(text, gap_note, *, model_text=None):
    """统一的「缺口下确定结论」拦截入口（第 69 轮）。

    为什么必须抽成一个入口：此前只有 `_understand` 的一条落库路径调用了拦截，
    `_persist_description`（习惯化与叙事复用）、`_publish_l4`、`_run_narrative`
    都**没有**调用。任何一条写入路径漏拦，"系统保证"就不成立。

    判定在**完整模型全文**上做（见 `_definite_in_model_output`），
    改写只落在要入库的 `text` 上——两者分开，避免"抽取丢了字段"导致漏拦。

    返回 (写入用文本, 命中词列表)。没有缺口或缺命中时原样返回。
    """
    if not gap_note:
        return text, []
    return _block_definite_under_gap(text, gap_note, model_text=model_text)


#: 判定依据标签（第 70 轮）：payload 必须能回答“这次拿什么文本判的”。
#: 只有 gap_blocked_terms=[] 时，读库的人无法区分「全文看过、确实没命中」
#: 与「手上没有全文、只看了落库文本」——两者证据等级不同，不能写成同形。
GAP_BASIS_MODEL_FULL = "model_full_text"
GAP_BASIS_L3_TEXT = "l3_text"
GAP_BASIS_L4_RENDER = "l4_rendered_text"
GAP_BASIS_STORED = "stored_text_only"
GAP_BASIS_NOT_CHECKED = "not_checked_no_gap"
#: 第 71 轮：L4 既没有同事件模型全文、也没有 L3 文本时**不做判定**。
#: 渲染文本（render_version）会丢掉 gap/conflict 条目，用它判定等于拿
#: 自己拼的视图冒充同级判定——宁可如实说“没判过”。
GAP_BASIS_NO_MODEL_TEXT = "no_model_text"

#: 第 71 轮：写进描述 payload 的模型全文长度上限（字符）。
#: 定这个上限的理由：payload 随每条描述版本落库，全文无限存会把库撑大；
#: 2048 字符足以覆盖现有结构化输出的全部字段（实测模型输出约 200–500 字），
#: 超限时截断并置 model_full_text_truncated=True，读库的人能看出截断过。
MODEL_FULL_TEXT_MAX_CHARS = 2048


def _gap_guard_basis(model_text, text, *, source=None, gap_note=None):
    """本次缺口判定的依据自述（第 70 轮），落进描述 payload。

    为什么需要它：第 69 轮把四条在线写入路径都接进了拦截，但其中两条
    路径（习惯化早退、L4 终版）手上不一定有模型全文。只说“拦过”而不说
    “拿什么文本拦的”，等于把不同证据等级的判定写成同一种结论。

    约定：
      - gap_note 为空 = **这一版没有缺口、拦截根本没跑**：这时不能写
        “看过全文没命中”（那是假装判定过），必须记 not_checked_no_gap；
        缺省 gap_note=None 表示调用方另有来源，不做这项覆盖；
      - source 给定时以它为准（第 71 轮起 L4 **不再**传 l4_rendered_text：
        渲染文本会丢 gap/conflict 条目，不能当同级依据；没有同级文本时
        传 no_model_text 并配 judged=False）；l4_rendered_text 常量保留，
        只用于读旧库的历史标签，新写入不再产生；
      - 未给 source 时：有模型全文记 model_full_text，否则 stored_text_only；
      - model_text_available 只反映这次真的拿到了全文，不推断；
      - stored_text_chars 是**判定前**待入库文本的长度（改写前），
        不随后缀变化——它记录的是“判了什么”，不是“最后写了什么”。
    """
    full = model_text if isinstance(model_text, str) else ""
    if not full.strip():
        full = ""
    if gap_note is not None and not gap_note:
        # 没有缺口就没有拦截：判定依据如实写“没检查过”，
        # 不把正常放行冒充满文判定。
        basis = GAP_BASIS_NOT_CHECKED
        source = None
    else:
        basis = source or (GAP_BASIS_MODEL_FULL if full
                           else GAP_BASIS_STORED)
    return {"gap_guard_basis": basis,
            "model_text_available": bool(full),
            "model_text_chars": len(full),
            "stored_text_chars": len(text) if isinstance(text, str) else 0}


def _bounded_model_text(model_text, limit=None):
    """把模型全文收进 payload 用的有界副本（第 71 轮）。

    为什么必须有界：全文随每条描述版本落库，无界保存会让库随事件数无限增长。
    超限时截断到 limit 并置 truncated 标记——截断是**如实标注**的降级，
    不是静默丢字：读库的人能看到 model_full_text_truncated=True。
    """
    if not isinstance(model_text, str) or not model_text.strip():
        return None
    cap = int(limit if limit is not None else MODEL_FULL_TEXT_MAX_CHARS)
    if cap < 1:
        cap = MODEL_FULL_TEXT_MAX_CHARS
    body = model_text.strip()
    return {"model_full_text": body[:cap],
            "model_full_text_chars": len(body),
            "model_full_text_truncated": len(body) > cap}


#: 第 76 轮：描述版本号撞键后的重试上限。
#: 超过上限仍撞键就**显式失败**（DescriptionVersionConflict），绝不静默丢版。
VERSION_CONFLICT_RETRIES = 3


class DescriptionVersionConflict(RuntimeError):
    """同一事件的描述版本号在重试上限内始终撞键（第 76 轮）。

    为什么要有这个异常：此前撞键的表现是 add_description 返回 False，
    调用侧不看返回值、照常记成一次成功——丢版被记成写入成功。现在这条路
    要么真的落库、要么抛这个异常，读日志的人能看见冲突，不会被静默吞掉。
    """


def _next_description_version(store, event_id):
    """该事件**库内当前最大版本号 + 1**（第 76 轮）。

    为什么不用 len(store.description_versions(event_id)) + 1：那是按行数算，
    并发写者会算出同一个版本号，后到的那条撞 (event, version) 唯一键。
    按 MAX(version)+1 取，版本号只会在已有最大值之上递增，不会重复。
    """
    row = store.conn.execute(
        "SELECT MAX(version) AS v FROM description_versions WHERE event_id=?",
        (event_id,)).fetchone()
    current = None
    if row is not None:
        try:
            current = row["v"]
        except (KeyError, IndexError, TypeError):
            current = row[0]
    try:
        return int(current or 0) + 1
    except (TypeError, ValueError):
        return 1


class _HabituationText(str):
    """命中文本（str 子类），额外携带该条目的模型全文（第 71 轮）。

    为什么用 str 子类：_habituation_hit 的既有契约是「返回文本」，
    调用方与用例按字符串比较/断言；改成 dict 会悄悄改掉对外形状。
    子类在 isinstance(x, str)、== "..."、拼接上都与原字符串一致，
    需要全文的判定侧再读 model_full_text 属性。
    """

    model_full_text = ""
    model_full_text_truncated = False
    model_full_text_chars = None


class UnderstandingWorker:
    """单实例、有界、可停止的理解调度器。"""

    MAX_QUEUE = 16

    def __init__(self, event_db, provider=None, *, model_ref=None,
                 stop_event=None,
                 prompt=DEFAULT_PROMPT, onset_frame_limit=3,
                 narrative_enabled=False, structured_prompt=False,
                 policy=None, max_queue=None):
        self.event_db = event_db
        self.provider = provider
        self.model_ref = model_ref or "unknown"
        self.stop_event = stop_event or threading.Event()
        self.prompt = prompt
        # 增强流水线（可选）：为 None 时完全不参与，零开销。
        self.enhancement = None
        # 慢系统的分层身份：慢系统只按这一版配置解释画面（与事件库的
        # config_version 同源，写进 L4 记录以便回溯）。
        self.config_version = "convergence-v1"
        # L1 预算：这一轮允许看几帧、拆几张图。默认保守（低消耗是硬标准）。
        self.l1_budget = L1Budget()
        # 第 70 轮：模型全文必须和它**属于哪个事件**一起记。
        # 只留文本不留事件号，后面的早退路径（习惯化）就可能把上一个事件的
        # 模型全文当成这个事件的判定依据——那是跨事件错配，不是“全文判定”。
        self._last_model_output = None
        self._last_model_output_event = None
        # 拆图钩子（可选）：仅当 L2 产出关系时调用。
        self.crop_hook = None
        # 习惯化缓存（可选）：仅复用人工确认过的描述。
        self.habituation = None
        # SSE 通知总线（可选）。
        self.bus = None
        # 首版理解的帧预算：实测每张图约 4.4s 固定成本、分辨率无关，
        # 1 帧 4.4s / 2 帧 6.8s / 3 帧 15.5s——帧数是延迟的主因。
        # 默认 3 帧保持既有行为（P2 要求最多三帧）；调小可换更低延迟。
        self.onset_frame_limit = max(1, min(3, int(onset_frame_limit or 3)))
        # 一次调用多要几样：描述之外再要人数、姿态、关系。
        # 不增加调用次数，只是把同一个模型的能力用足。
        self.structured_prompt = bool(structured_prompt)
        # 分层提示词配置：角色 + 用户需求 + 场所记忆。None 表示不用策略层，
        # 退回只要求“描述/人/关系”的简单结构化提示词。
        self.policy = dict(policy or {}) if policy else None
        # 补漏节奏：队列空闲时回补"还没有描述"的事件。
        # 描述可以滞后，但绝不能因为队列满就永远没有。
        # 叙事层（回答“为什么/接下来”）：默认关闭——它每次会多调一次模型，
        # 属于成本取舍，需要显式开启。开启后仍只在队列空闲时运行，
        # 绝不拖慢首版理解（延迟谱分层：秒级给事实，分钟级给叙事）。
        self.narrative_enabled = bool(narrative_enabled)
        from .bounded_cache import LRUCounter
        self._narrative_attempts = LRUCounter(1024)
        self._last_narrative_at = 0.0
        self.retry_interval_s = 15.0
        self.retry_batch = 2
        self.retry_max_attempts = 3
        self._last_retry_at = 0.0
        # 故意不设字数上限：描述里的衣着、携带物、动作、位置正是用户用来
        # 比对找人的信息。提速应从调用次数与调度上省，不能从信息上省。
        # 严格优先队列：价值高的先出队，满了按价值淘汰（不是无差别丢弃）。
        # 第 57 轮：允许在**构造时**指定队列容量。在此之前只能先建再改
        # MAX_QUEUE 常量，队列实际 maxsize 早已按旧值固定——那类测试
        # 根本触发不到拒绝/deferred 分支（p56 就踩了）。
        self._queue = _ValueQueue(
            maxsize=(self.MAX_QUEUE if max_queue is None
                     else max(1, int(max_queue))))
        # 同事件单飞合并：新素材并入该事件**尚未开始**的调用；一次调用已在
        # 执行时，后续素材塌缩成该事件唯一一条跟进调用（合并而非排队，
        # 2026-11-14 设计）。没有固定间隔节流——素材永不因间隔被丢弃。
        self._pending = {}
        self._deferred = {}
        # 第 53 轮：**按事件**保留累计账目。同一事件后续提交（close、
        # 忙碌跟进）必须并入同一份账目；此前每次 submit 新建 Ledger，
        # 后面那次的 payload 只带自己的记录，前面的损失凭空消失。
        # 第 54 轮：加安全生命周期——在途引用计数 + 有界保留，
        # 事件无在途/待跟进任务且有落库描述后释放，避免只增不减。
        self._event_ledgers = {}
        self._ledger_refs = {}
        # 第 57 轮：账目代次 + 落库失败计数。
        # 代次用于"保存期间有新提交接管"时判定该不该删（见 _release_ledger）。
        self._ledger_gen = {}
        self._ledger_persist_failures = {}
        self.MAX_EVENT_LEDGERS = 256
        self._pending_lock = threading.Lock()
        self._thread = None
        self._lock = threading.Lock()
        # 第 67 轮：合并类计数也必须有显式 0 初值。
        # 此前它们是**懒创建**的：从未合并时 status() 里根本没有 merged 键，
        # `.get("merged")` 读作 None，与 submitted/ok 的 0 语义不一致——
        # 下游无法区分"没有合并"与"字段缺失"。
        self._stats = {"submitted": 0, "dropped": 0, "ok": 0,
                       "failed": 0, "last_error": None,
                       "merged": 0, "merged_close": 0, "evicted": 0,
                       "enhanced": 0, "narratives": 0, "recovered": 0,
                       "abandoned": 0}
        # 文件分析模式：不节流、队列满时等待而不是丢弃——分析要的是完整，
        # 读帧可以等模型（实时值守保持"绝不阻塞相机线程"）。
        self.block_when_full = False
        self._active = 0

    def _retain_ledger(self, event_id):
        """在途引用 +1（第 54 轮）。账目在排队/执行/合并期间必须有效。"""
        self._ledger_refs[event_id] = self._ledger_refs.get(event_id, 0) + 1

    def _release_ledger(self, event_id, *, failed=False):
        """处理完一件后**按需**释放账目（第 54 轮；第 57 轮分段加锁）。

        释放条件（全部满足）：
          - 无在途引用（排队/执行中都已结束）；
          - 没有待跟进条目（_pending / _deferred 都没有它）；
          - 本次没有失败（失败可能被回收补漏，账目必须留着）；
          - 历史已**落地**（先保全再释放）。

        **第 57 轮：分成三段，DB IO 不在锁内。**
          1. 短临界区：核条件，记下 `(ledger 对象, 代次)`；
          2. 锁外：把该 `ledger` 落库（DB IO，不持锁）；
          3. 短临界区：复核「仍是同一个 ledger 且代次未变 且 仍无引用/待跟进」
             才真正删除。保存期间若有新提交接管，则**不删**——新记录与新
             引用不能被释放线程抹掉。

        失败处置有界：连续失败达 `MAX_LEDGER_PERSIST_FAILURES` 次后，
        记录 `ledger_persist_dropped` 并允许释放（内存不能无限占着），
        但**绝不静默**——每次都计数，最后一次写明确原因。
        """
        # ---- 1) 短临界区：核条件 + **冻结快照** ----
        with self._pending_lock:
            busy = (event_id in self._pending
                    or event_id in self._deferred)
            refs = self._ledger_refs.get(event_id, 0)
            ledger = self._event_ledgers.get(event_id)
            if ledger is None:
                self._ledger_refs.pop(event_id, None)
                return True
            generation = self._ledger_gen.get(event_id, 0)
            # 第 58 轮：**在临界区内冻结快照**。
            # 落库用这份冻结值，而不是锁外再读 live 对象——否则保存期间
            # 同对象的追加会被"旧快照"覆盖回去（丢账）。
            frozen = ledger.as_dict()
            # 第 58 轮：failed 也要先保全。此前 failed=True 直接 return，
            # 失败事件的损失只能留在内存里等下次；一旦不再有释放机会
            # （例如事件已结束、worker 随后停机）就永远落不了库。
            # 现在：失败时不做"释放"（内存保留，等补漏），但**照常落库**。
            may_release = not (refs > 0 or busy or failed)

        # ---- 2) 锁外：落库（DB IO，不持锁）----
        ok = self._persist_ledger_frozen(event_id, frozen)
        if not ok:
            failures = self._ledger_persist_failures.get(event_id, 0) + 1
            self._ledger_persist_failures[event_id] = failures
            with self._lock:
                self._stats["ledger_persist_failed"] = (
                    self._stats.get("ledger_persist_failed", 0) + 1)
            if failures < self.MAX_LEDGER_PERSIST_FAILURES:
                # 有界退让：保留在内存，下次再试
                return False
            # 连续失败到上限：允许释放内存，但必须在**事件作用域**留下痕迹
            self._mark_ledger_damage(event_id, ledger,
                                     reason="ledger_persist_dropped")
            with self._lock:
                self._stats["ledger_persist_dropped"] = (
                    self._stats.get("ledger_persist_dropped", 0) + 1)
                self._stats["last_error"] = "ledger_persist_dropped"
        else:
            self._ledger_persist_failures.pop(event_id, None)

        if not may_release:
            # 失败/仍有在途：内存保留（历史已尽力保全）
            return False

        # ---- 3) 补偿落库：保存期间有新追加/合并时，必须再存一次 ----
        # 第 59 轮：只在"代次变了就放弃"是不够的——那样新追加只留在内存，
        # 库停在旧快照上，直到下次释放才有机会写（可能永远没有）。
        # 这里做**有界**补偿：重新冻结→再落库，直到库与内存一致或到上限。
        for _attempt in range(self.MAX_LEDGER_RESAVE_ATTEMPTS):
            with self._pending_lock:
                current = self._event_ledgers.get(event_id)
                if current is None:
                    return True
                if (self._ledger_gen.get(event_id, 0) == generation
                        and current is ledger):
                    break
                # 代次已前进：把最新内容重新冻结，锁外再写一次
                ledger = current
                generation = self._ledger_gen.get(event_id, 0)
                frozen = ledger.as_dict()
            if not self._persist_ledger_frozen(event_id, frozen):
                return False

        # ---- 4) 短临界区：复核后才删 ----
        with self._pending_lock:
            if self._event_ledgers.get(event_id) is not ledger:
                # 保存期间有新提交接管（新 ledger）：不删别人的
                return False
            if self._ledger_gen.get(event_id, 0) != generation:
                return False
            if self._ledger_refs.get(event_id, 0) > 0:
                return False
            if event_id in self._pending or event_id in self._deferred:
                return False
            self._ledger_refs.pop(event_id, None)
            self._event_ledgers.pop(event_id, None)
            self._ledger_gen.pop(event_id, None)
            self._ledger_persist_failures.pop(event_id, None)
            return True

    def _trim_ledgers(self):
        """有界兜底：超过上限时淘汰**无在途引用**的最老账目。

        正常情况下 _release_ledger 已让规模跟随在途事件；这里只防
        "大量失败事件长期未收口"这种极端，绝不淘汰在手任务的账目。
        """
        if len(self._event_ledgers) <= self.MAX_EVENT_LEDGERS:
            return
        with self._pending_lock:
            busy_ids = set(self._pending) | set(self._deferred)
        for event_id in list(self._event_ledgers):
            if len(self._event_ledgers) <= self.MAX_EVENT_LEDGERS:
                break
            if event_id in busy_ids or self._ledger_refs.get(event_id, 0) > 0:
                continue
            # 第 56 轮：淘汰前先把尚未落地的损失保全（release 内部会先落库，
            # 落库失败则不释放）。这里不绕过 _release_ledger，避免两条路径
            # 对"何时算已保全"给出不同答案。
            self._release_ledger(event_id)

    def _ledger_for_event(self, event_id):
        """取（或建）该事件的**累计**选材账目。

        第 53 轮：账目按事件持有，跨 submit/合并/末端重选累加，永不清零。
        第 56 轮：内存里没有时，**从落库记录恢复**——释放是内存回收，
        不是事件历史的删除。同一事件随后到达的 close / 迟到提交必须接着
        之前的累计（否则 complete 会从 False 变回 True，等于洗掉损失）。
        """
        from .l1_material import SelectionLedger
        ledger = self._event_ledgers.get(event_id)
        if ledger is not None:
            return ledger
        ledger = (self._load_persisted_ledger(event_id)
                  or SelectionLedger())
        # 第 58 轮：恢复时也要把事件作用域的**受损标记**带回来。
        # 否则后续成功会把 complete 写回 True，历史受损被洗掉。
        if getattr(ledger, "damage", None) is None:
            damage = self._load_ledger_damage(event_id)
            if damage:
                ledger.damage = dict(damage)
        with self._pending_lock:
            self._event_ledgers[event_id] = ledger
            # 第 57 轮：每次"接管/新建"递增代次。保存线程依赖它判断
            # "我保存期间是否已被新提交接管"，从而不误删新账目。
            self._ledger_gen[event_id] = (self._ledger_gen.get(event_id, 0) + 1)
        return ledger

    def record_gap(self, event_id, ledger, *, kind, detail=None):
        """登记一次**覆盖缺口**（第 60 轮，线 C）。

        gaps 与 dropped 的区别（报告必须分开说）：
          dropped = 选材预算/重复淘汰掉的候选（正常记账，事件信息未必受损）；
          gaps    = 证据**根本没被处理**：预算不足未能理解、材料被有界
                    保留回收、停机时仍有待处理材料。
        有 gap 就 complete=False，不允许写成"干净的完整"。
        同一 (kind, round) 只记一次，避免重复处理把缺口数量虚增。
        """
        if ledger is None:
            return False
        round_no = len(getattr(ledger, "rounds", ()) or ())
        gaps = getattr(ledger, "gaps", None)
        if gaps is None:
            return False
        for existing in gaps:
            if (existing.get("kind") == kind
                    and existing.get("round") == round_no):
                return False
        gaps.append({"kind": str(kind),
                     "round": round_no,
                     "at": time.time(),
                     "detail": dict(detail) if isinstance(detail, dict)
                               else ({} if detail is None else {"note": str(detail)})})
        with self._pending_lock:
            if self._event_ledgers.get(event_id) is ledger:
                self._ledger_gen[event_id] = (
                    self._ledger_gen.get(event_id, 0) + 1)
        return True

    def _ledger_append(self, event_id, ledger, *, stage, report,                       kept_frames):
        """在账目上追加一轮，并**递增代次**（第 58 轮）。

        为什么追加也要动代次：释放流程会「临界区冻结快照 → 锁外落库 →
        复核代次才删」。若只有新建/接管才 +1，则保存期间对**同一对象**
        的追加不会被复核发现，旧快照落库后会把新追加覆盖掉（丢账）。
        追加时 +1，复核必然不通过，于是不删、下次再存。
        """
        ledger.record(stage=stage, report=report, kept_frames=kept_frames)
        with self._pending_lock:
            if self._event_ledgers.get(event_id) is ledger:
                self._ledger_gen[event_id] = (
                    self._ledger_gen.get(event_id, 0) + 1)
        return ledger

    def _load_persisted_ledger(self, event_id):
        """从该事件已落库的描述恢复累计账目（第 56 轮）。

        只读最新一版描述的 payload.selection；没有记录或数据坏掉时返回 None，
        由调用方从空账目开始（如实标未知，不猜历史）。
        """
        from .l1_material import SelectionLedger
        try:
            from .event_store import EventStore
            store = EventStore(self.event_db)
        except Exception:  # noqa: BLE001
            return None
        try:
            versions = store.description_versions(event_id)
            if versions:
                data = __import__("json").loads(
                    versions[-1]["payload"] or "{}")
                ledger = SelectionLedger.from_dict(data.get("selection"))
                if ledger is not None:
                    return ledger
            # 没有 description（首次推理失败）时，账目保存在事件 payload 里
            row = store.conn.execute(
                "select payload from events where event_id=?",
                (event_id,)).fetchone()
            if row is None:
                return None
            data = __import__("json").loads(row["payload"] or "{}")
            return SelectionLedger.from_dict(
                data.get(self.LEDGER_PAYLOAD_KEY))
        except Exception:  # noqa: BLE001
            return None
        finally:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass

    #: 事件 payload 里保存累计账目的键（与 description 的 selection 同构）。
    LEDGER_PAYLOAD_KEY = "selection_ledger"

    #: 账目落库连续失败几次后允许释放（有界处置，绝不无限占用）。
    MAX_LEDGER_PERSIST_FAILURES = 3

    #: 释放时的**补偿落库**上限（保存期间有新追加/合并时重存几次）。
    MAX_LEDGER_RESAVE_ATTEMPTS = 4

    @staticmethod
    def _apply_selection_snapshot(store, event_id, snapshot):
        # 第 62 轮：唯一的账目落库写入口。此前 frozen / snapshot / now
        # 三条路径各写各的，只有 frozen 遵守不可变规则，于是停机保全
        # （走 snapshot）仍会把已 complete=True 的版本改写成带 gap 的样子。
        # 现在统一为：
        #   1) 快照**始终**写事件 payload（事件作用域，非破坏性）；
        #   2) 只有最新版尚未 complete 且新快照是其超集，才同步进该版；
        #   3) 已 complete 的版本一律不改写。
        if not isinstance(snapshot, dict):
            return False
        ok = store.merge_event_payload(
            event_id, {UnderstandingWorker.LEDGER_PAYLOAD_KEY: snapshot})
        try:
            versions = store.description_versions(event_id)
            if not versions:
                return bool(ok)
            latest = versions[-1]
            payload = __import__('json').loads(latest['payload'] or '{}')
        except Exception:  # noqa: BLE001
            return bool(ok)
        stored = payload.get('selection')
        if stored == snapshot:
            return bool(ok)
        if not isinstance(stored, dict):
            payload['selection'] = snapshot
        elif stored.get('complete') is True:
            return bool(ok)
        elif UnderstandingWorker._ledger_prefix_compatible(stored,
                                                           snapshot):
            payload['selection'] = snapshot
        else:
            return bool(ok)
        try:
            store.conn.execute(
                'update description_versions set payload=? '
                'where description_id=?',
                (__import__('json').dumps(payload, ensure_ascii=False),
                 latest['description_id']))
            store.conn.commit()
        except Exception:  # noqa: BLE001
            return bool(ok)
        return bool(ok)

    @staticmethod
    def _ledger_prefix_compatible(stored, frozen):
        """新版账目是否是旧版的**超集**（旧 rounds 是新 rounds 的前缀）。

        只有这种情况才允许把新快照同步进那一版描述：它是同一份历史在推进，
        不是把历史改写成另一副样子。
        """
        if not isinstance(stored, dict) or not isinstance(frozen, dict):
            return False
        old_rounds = stored.get("rounds") or []
        new_rounds = frozen.get("rounds") or []
        if len(new_rounds) < len(old_rounds):
            return False
        try:
            for index, round_info in enumerate(old_rounds):
                if round_info != new_rounds[index]:
                    return False
        except (TypeError, IndexError):
            return False
        return True

    def _persist_ledger_frozen(self, event_id, frozen):
        """把**已冻结的快照**落库（第 58 轮，锁外调用）。

        与 `_persist_ledger_snapshot` 的区别：入参是 `as_dict()` 的冻结值，
        不是 live 对象。冻结发生在短临界区内，保证「我要保存的内容」
        与「保存时的账目状态」一致，不会被并发追加改掉一半。
        """
        if not isinstance(frozen, dict):
            return False
        try:
            from .event_store import EventStore
            store = EventStore(self.event_db)
        except Exception:  # noqa: BLE001
            return False
        try:
            return self._apply_selection_snapshot(store, event_id, frozen)
        finally:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass

    def _mark_ledger_damage(self, event_id, ledger, *, reason):
        """在**事件作用域**记录账目受损（第 58 轮）。

        为什么必须写事件而不是只记 worker 计数：保存失败属于该事件的
        历史缺陷，重启/换 worker 后仍必须可见，否则后续成功会把历史
        写成干净的 complete=True，看起来像从未丢过账。

        写入内容：`events.payload.ledger_damage = {reason, at, ...}`；
        同时把 `ledger.damage` 置位（内存侧一致），并尽力再落一次快照。
        """
        import time as _time
        stamp = _time.time()
        info = {"reason": str(reason),
                "at": stamp,
                "dropped_count": len(getattr(ledger, "dropped", ()) or ()),
                "note": "ledger snapshot could not be persisted; "
                        "history may be incomplete"}
        if ledger is not None and getattr(ledger, "damage", "missing") is None:
            try:
                ledger.damage = dict(info)
            except Exception:  # noqa: BLE001
                pass
        if ledger is not None:
            # 尽力再落一次（带 damage），失败不再重试计数
            self._persist_ledger_frozen(event_id, ledger.as_dict())
        try:
            from .event_store import EventStore
            store = EventStore(self.event_db)
        except Exception:  # noqa: BLE001
            return False
        try:
            ok = store.merge_event_payload(
                event_id, {"ledger_damage": info})
            return bool(ok)
        except Exception:  # noqa: BLE001
            return False
        finally:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass

    def _load_ledger_damage(self, event_id):
        """读事件作用域的账目受损标记（第 58 轮，恢复时用）。"""
        try:
            from .event_store import EventStore
            store = EventStore(self.event_db)
        except Exception:  # noqa: BLE001
            return None
        try:
            row = store.conn.execute(
                "select payload from events where event_id=?",
                (event_id,)).fetchone()
            if row is None:
                return None
            data = __import__("json").loads(row["payload"] or "{}")
            damage = data.get("ledger_damage")
            return dict(damage) if isinstance(damage, dict) else None
        except Exception:  # noqa: BLE001
            return None
        finally:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass
    def _persist_ledger_snapshot(self, event_id, ledger):
        """把**指定** ledger 快照落库（第 57 轮，锁外调用）。

        与 `_persist_ledger_now` 的区别：本方法接收 ledger 本体，不读
        `_event_ledgers`——因为调用方在短临界区已取好对象，落到锁外再读
        可能已被别的线程替换。

        写法是**替换快照**：`payload[LEDGER_PAYLOAD_KEY]` / `selection`
        整体覆盖为 `ledger.as_dict()`（完整累计值），不做增量合并。
        """
        snapshot = ledger.as_dict()
        if ledger is None:
            return True
        try:
            from .event_store import EventStore
            store = EventStore(self.event_db)
        except Exception:  # noqa: BLE001
            return False
        try:
            return self._apply_selection_snapshot(store, event_id, snapshot)
        finally:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass

    def _persist_ledger_now(self, event_id):
        """把账目**立即**落库（第 56 轮，第 57 轮改为不依赖 description）。

        用于：容量淘汰前保全尚未落地的损失；释放前确认历史已落地。

        **第 57 轮修正**：首次推理就失败的事件**没有 description**，旧实现
        直接 `return False`——等于这类事件的损失永远无法保全，只能靠内存
        无限占着，或随释放丢掉。现在改为复用**既有**事件行 payload
        （`EventStore.merge_event_payload`，本来就在用），不新建表、
        也**不伪造理解结果**（绝不为了存账目写一条假 description）。

        写法是**替换快照**而非合并：`payload[LEDGER_PAYLOAD_KEY]` 整体覆盖为
        当前账目的 `as_dict()`。原因：调用方拿到的就是完整累计账目，
        合并旧值反而会把已算进来的历史再叠一遍。事件作用域天然满足。
        """
        ledger = self._event_ledgers.get(event_id)
        if ledger is None:
            return True
        try:
            from .event_store import EventStore
            store = EventStore(self.event_db)
        except Exception:  # noqa: BLE001
            return False
        try:
            return self._apply_selection_snapshot(store, event_id,
                                                ledger.as_dict())
        finally:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass

    def submit(self, event_id, frame_bgr, evidence_refs=(), observed_at=None,
               *, frames=None, object_facts=None, stage="onset",
               missing_frames=(), priority=0, motions=None,
               source_frames=None, detection_drops=0, gated_skips=0):
        """非阻塞投递；队列满则丢弃并计数（绝不阻塞相机线程）。

        missing_frames：显式声明的缺失帧位（如 "pre_frame"）。方案要求
        前帧缺失必须标注，不能静默只送 1 帧。
        """
        if self.provider is None:
            with self._lock:
                self._stats["dropped"] += 1
                self._stats["last_error"] = "provider_unavailable"
            self._record_attempt(event_id, "provider_unavailable",
                                 "未配置理解模型")
            return False
        # 低分辨率帧直接拒绝：实测这类输入会产生编造描述（把 64x36 的
        # 无人画面说成“有几个人物在活动”）。拒绝优于编造。
        shape = getattr(frame_bgr, "shape", None)
        if shape is not None and len(shape) >= 2:
            pixels = int(shape[0]) * int(shape[1])
            if pixels < MIN_FRAME_PIXELS:
                with self._lock:
                    self._stats["dropped"] += 1
                    self._stats["last_error"] = "frame_too_small"
                self._record_attempt(
                    event_id, "dropped",
                    "帧过小 %dx%d < %d 像素" % (shape[1], shape[0],
                                                 MIN_FRAME_PIXELS))
                return False
        # 第 51 轮：先算出逐帧记录与选材后的帧列表，再组装 item。
        # frames 键必须保留（既有消费方依赖），frame_facts 供新链路用，
        # 两者来自**同一次**选材，不会出现两套互相矛盾的来源。
        # 第 52 轮：调用方可能只给单帧 frame_bgr（不传 frames）。
        # 仍要为它建立源帧记录——否则身份/事实全丢，下游只能猜。
        _frame_list = list(frames) if frames else (
            [frame_bgr] if frame_bgr is not None else [])
        # 第 59 轮：submit 阶段保留**材料预算**，而不是直接裁到发送预算。
        # 否则上游材料永远不超过 L3 发送预算，末端重选必然无淘汰——
        # 重选记账整段走不到（生产库从未出现 l3_reselect 轮的真因）。
        # 发送张数仍由 L3 的 max_frames 严格限制，模型调用次数与图片数不变。
        #
        # **只有存在增强链时才放宽**：末端重选发生在 L3，没有增强链就没有
        # 重选环节；此时放宽只会让"被裁掉的帧"既不进请求也不进账目，
        # 那才是真的漏账。无增强链时仍按发送预算当场裁、当场记账。
        _material_budget = self._effective_budget()
        _submit_keep = (self.onset_frame_limit if stage == "onset" else 3)
        if getattr(self, "enhancement", None) is not None:
            _submit_keep = max(
                _submit_keep,
                int(getattr(_material_budget, "material_frames", 0) or 0))
        _selected_facts, _submit_report = (UnderstandingWorker._build_frame_facts(
            _frame_list,
            limit=_submit_keep,
            facts=tuple(object_facts or ()),
            motions=(list(motions) if motions else None),
            stage=stage, event_id=event_id, observed_at=observed_at,
            source_frames=source_frames)
            if _frame_list else ([], None))
        _selected_frames = [record.frame for record in _selected_facts]
        # 第 52 轮：首轮选材账目（后面的合并会累加，不会被重选抹掉）
        # 第 53 轮：报告来自**返回值**，不读类级单例。
        _ledger = self._ledger_for_event(event_id)
        # 第 58 轮：追加走统一入口（会递增代次，防旧快照覆盖新追加）
        self._ledger_append(event_id, _ledger, stage=stage,
                            report=_submit_report,
                            kept_frames=_selected_facts)
        # 第 63 轮：检测在快系统侧被丢弃（队列满）属于**覆盖受损**，
        # 必须在事件作用域可见。只留进程级计数的话，事件历史看起来完好，
        # 事后无从知道那段时间漏了检测。
        if int(detection_drops or 0) > 0:
            _ledger.detection_drops = (
                int(getattr(_ledger, "detection_drops", 0) or 0)
                + int(detection_drops))
            self.record_gap(event_id, _ledger,
                            kind="detection_dropped",
                            detail={"count": int(detection_drops)})
        # 门控跳过也是覆盖证据：静物长时间不检测时，事件历史必须能看出
        # "这段时间没有新检测"，否则慢变化/小目标被漏掉后无从追溯。
        if int(gated_skips or 0) > 0:
            _ledger.gated_skips = (
                int(getattr(_ledger, "gated_skips", 0) or 0)
                + int(gated_skips))
            self.record_gap(event_id, _ledger,
                            kind="detection_gated",
                            detail={"count": int(gated_skips)})
        item = {"event_id": event_id, "frame": frame_bgr,
                "evidence_refs": tuple(evidence_refs),
                "observed_at": observed_at if observed_at is not None else time.time(),
                # 首次提交也要限帧：方案要求最多 3 帧（保留首尾）。
                # 只在合并时截断会让一次传入 5 帧直接送模型（已实测）。
                # 首版（onset）按预算裁帧：实测帧数是延迟主因，
                # 少送一帧约省 2.4s。裁掉的帧不是"缺失"，不写 missing_frames。
                # 第 51 轮：建立**逐帧材料记录**并全程保留。
                # 不再返回裸图（那会在返回处丢掉身份/事实/原因），
                # 也不再把任务级 facts 套给每一帧。
                # 第 51 轮：建立逐帧记录；**同时**保留 frames 键——
                # _understand 等既有消费方仍读 item.get("frames")，
                # 只给 frame_facts 会让它们退回单帧（全量回归已抓到）。
                "frame_facts": _selected_facts,
                # 第 52 轮：源帧记录一并保留，供 handoff 与账目使用。
                "source_frames": tuple(source_frames or ()),
                "frames": _selected_frames,
                "object_facts": tuple(object_facts or ()),
                # 第 52 轮：本次提交的选材账目（后续合并会往里累加，
                # 永不清零）。首轮就把 report 记进来，避免"只有合并才有账目"。
                "selection_ledger": _ledger,
                # 第 50 轮：逐帧运动占比（与送入的 frames 对齐），
                # 供选帧判断转折；没有就为 None（不编造）。
                "motions": (tuple(float(m) for m in motions)
                            if motions else ()),
                "missing_frames": tuple(missing_frames or ()),
                # 优先级只影响排队顺序：偏离场所基线的先理解，
                # 但任何事件都仍然会排上，绝不会因为优先级被永久跳过。
                "priority": int(priority or 0),
                "stage": stage}
        with self._pending_lock:
            existing = self._pending.get(event_id)
            if existing is not None and not existing.get("started"):
                # 该事件还有一条没开始的调用：新素材并进去，不再多排一条。
                # 结束帧并入开始调用时一次调用同时看到开始与结束（实测
                # 队列饱和时闭合几乎总落在开始任务出队之前，这样能把每
                # 事件两次调用减为一次，帧不减、信息不丢）。
                self._merge_into(existing, item)
                # 第 59 轮：合并也算一次**追加**，必须递增代次。
                # `_merge_into` 是 staticmethod、拿不到实例代次表，因此在
                # 调用点补：否则保存线程冻结的旧快照落库后会把合并追加
                # 覆盖掉（新追加只留在内存，且复核发现不了）。
                self._ledger_gen[event_id] = (
                    self._ledger_gen.get(event_id, 0) + 1)
                merged_close = (item.get("stage") == "close"
                                and existing.get("stage") != "close")
                with self._lock:
                    if merged_close:
                        self._stats["merged_close"] = (
                            self._stats.get("merged_close", 0) + 1)
                    else:
                        self._stats["merged"] = (
                            self._stats.get("merged", 0) + 1)
                return True
            # 没有未开始的调用（首条提交，或该事件的调用正在执行）：
            # 塌缩成唯一一条跟进调用——执行期间的后续素材都会并入它。
            self._pending[event_id] = item
        if self.block_when_full:
            # 等出空位再入队：不挤掉、不丢弃。停止信号到达时放弃等待。
            while self._queue.qsize() >= self._queue.maxsize \
                    and not self.stop_event.wait(0.05):
                pass
        # 第 56 轮（竞态修复）：引用必须在**消费者可能看到任务之前**建立。
        # 此前先 put 再 retain，消费者可能在两步之间就取走并处理完，
        # 那时 refs 还是 0、pending 也已清空 → 账目被提前释放并落库，
        # 随后这里的 retain 记在一个"已释放"的事件上，形成悬挂引用。
        self._retain_ledger(event_id)
        with self._pending_lock:
            accepted, evicted = self._queue.put(
                self._item_value(item), item)
        if not accepted:
            with self._pending_lock:
                self._deferred[event_id] = item
        if evicted is not None:
            with self._lock:
                self._stats["evicted"] = (
                    self._stats.get("evicted", 0) + 1)
            evicted_id = (evicted.get("event_id")
                          if isinstance(evicted, dict) else None)
            if evicted_id:
                # 第 61 轮（C3）：队列挤出**当时**就要在事件上可见。
                # 以前只塞进 _deferred，若那件随后被处理掉，挤出的痕迹
                # 就完全消失了；若拖到停机才变成 abandoned_on_stop，
                # 也不是"回收当时可见"。这里立即记一次 gap。
                _evicted_ledger = self._ledger_for_event(evicted_id)
                if _evicted_ledger is not None:
                    _evicted_ledger.evicted_materials += 1
                    self.record_gap(evicted_id, _evicted_ledger,
                                    kind="material_evicted_from_queue",
                                    detail={"stage": (evicted.get("stage")
                                                     if isinstance(evicted, dict)
                                                     else None)})
                with self._pending_lock:
                    self._deferred[evicted_id] = evicted
        with self._lock:
            self._stats["submitted"] += 1
        return True

    def _promote_deferred(self):
        """Keep one merged slot per waiting event when the ready queue is full."""
        with self._pending_lock:
            while self._deferred and self._queue.qsize() < self._queue.maxsize:
                event_id = next(iter(self._deferred))
                item = self._deferred.pop(event_id)
                self._queue.put(self._item_value(item), item)

    @staticmethod
    def _merge_into(existing, incoming):
        """把新素材并入未开始的调用（帧保首尾、事实去重、优先级取高）。

        结束帧并入开始调用时置 merged_close：读的人需要知道这一版同时
        覆盖了开始与结束。stage 保持原调用的阶段语义（onset 保留取
        前帧的组装规则）。
        """
        # 第 51 轮：合并**逐帧记录**，而不是裸帧 + 一份任务级 facts。
        # 给全部帧套同一份 facts、或裁图后 motions 索引错位，都是本轮任务
        # 明令禁止的；这里以 frame_facts 为主，缺省才退回裸帧（如实标未知）。
        existing_facts = list(existing.get("frame_facts") or ())
        incoming_facts = list(incoming.get("frame_facts") or ())
        if not existing_facts and existing.get("frames"):
            existing_facts = UnderstandingWorker._build_frame_facts(
                list(existing.get("frames") or []), limit=3,
                facts=tuple(existing.get("object_facts") or ()),
                motions=list(existing.get("motions") or ()) or None,
                stage=existing.get("stage") or "onset",
                event_id=existing.get("event_id"),
                observed_at=existing.get("observed_at"))
        if not incoming_facts and incoming.get("frames"):
            incoming_facts = UnderstandingWorker._build_frame_facts(
                list(incoming.get("frames") or []), limit=3,
                facts=tuple(incoming.get("object_facts") or ()),
                motions=list(incoming.get("motions") or ()) or None,
                stage=incoming.get("stage") or "onset",
                event_id=incoming.get("event_id"),
                observed_at=incoming.get("observed_at"))
        # 两侧都没有记录（调用方只给了单帧 frame、没给 frames）时，
        # 必须保留裸帧：否则合并后 frames 变空，_understand 会丢素材。
        raw_existing = [f for f in (
            existing.get("frames") or [existing.get("frame")]) if f is not None]
        raw_incoming = [f for f in (
            incoming.get("frames") or [incoming.get("frame")]) if f is not None]
        if not existing_facts and not incoming_facts:
            merged_raw = []
            for group in (raw_existing, raw_incoming):
                for frame in group:
                    if frame is not None:
                        merged_raw.append(frame)
            existing["frame_facts"] = []
            existing["frames"] = merged_raw[:3] if len(merged_raw) > 3 else merged_raw
        else:
            # 第 52 轮：合并进来的可能是 close。
            # 仍按原 onset 阶段选材，会漏掉结束阶段语义
            # （结束帧应参与 end 判定与覆盖策略）。
            _merged_stage = (
                "close" if (incoming.get("stage") == "close"
                            or existing.get("merged_close"))
                else (existing.get("stage") or "onset"))
            merged_facts, _merge_report = (
                UnderstandingWorker._select_frame_facts(
                    existing_facts, incoming_facts, limit=3,
                    stage=_merged_stage, keep_report=True))
            existing["frame_facts"] = merged_facts
            existing["frames"] = [item.frame for item in merged_facts]
            # 累计账目：合并时的丢弃不能被后续重选抹掉
            _ledger = existing.get("selection_ledger")
            if _ledger is None:
                from .l1_material import SelectionLedger
                _ledger = SelectionLedger()
                existing["selection_ledger"] = _ledger
            # 注：`_merge_into` 是 staticmethod，拿不到实例的代次表。
            # 这里直接 record 是安全的：合并发生在 submit 持 _pending_lock
            # 期间，且 _pending[event_id] 仍存在 → 释放流程的 busy 判定为真，
            # 不可能在此时释放账目，因此无需代次保护。
            _ledger.record(stage=_merged_stage, report=_merge_report,
                           kept_frames=merged_facts)
        existing["evidence_refs"] = tuple(dict.fromkeys(
            tuple(existing.get("evidence_refs") or ()) +
            tuple(incoming.get("evidence_refs") or ())))
        existing["object_facts"] = tuple(dict.fromkeys(
            tuple(existing.get("object_facts") or ()) +
            tuple(incoming.get("object_facts") or ())))
        # 第 51 轮：motions 不再单独合并。
        # 旧做法把两份 motions 拼接后与"裁剪过的 frames"配对，索引必然错位
        # （任务明令禁止："裁掉图片却保留原 motions 索引"）。
        # 现在运动占比随 FrameFact 一起走，这里同步写一份仅供旧消费方读取。
        _merged_records = existing.get("frame_facts") or ()
        existing["motions"] = tuple(
            item.motion for item in _merged_records
            if getattr(item, "motion", None) is not None)
        if incoming.get("frame") is not None:
            existing["frame"] = incoming["frame"]
        existing["observed_at"] = max(existing["observed_at"], incoming["observed_at"])
        existing["priority"] = max(int(existing.get("priority") or 0),
                                   int(incoming.get("priority") or 0))
        existing["missing_frames"] = tuple(dict.fromkeys(
            tuple(existing.get("missing_frames") or ()) +
            tuple(incoming.get("missing_frames") or ())))
        if incoming.get("stage") == "close" and existing.get("stage") != "close":
            existing["merged_close"] = True

    def wait_idle(self, timeout=None, poll=0.1):
        """等到队列清空且没有正在处理的任务；超时或停止返回 False。

        文件分析结束时用：所有事件的理解都做完，才算这次分析完成。
        模型不可用时立即返回 True（不会有任务）。
        """
        if self.provider is None or self._thread is None:
            return True
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                active = self._active
            with self._pending_lock:
                pending = len(self._pending)
            if active == 0 and pending == 0 and self._queue.qsize() == 0:
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            if self.stop_event.wait(poll):
                return False

    @staticmethod
    def _item_value(item):
        """任务价值：有对象框、有对象事实的优先，帧多的优先。

        这是**排序依据**，不是"重要性判定"：只用来决定队列满时先牺牲谁，
        不据此宣称某个事件不重要。
        """
        if not isinstance(item, dict):
            return 0
        facts = item.get("object_facts") or ()
        frames = item.get("frames") or ()
        score = int(item.get("priority") or 0)
        if facts:
            score += 100 * len(facts)
        score += 10 * min(len(frames), 3)
        if item.get("frame") is not None:
            score += 1
        return score

    def start(self):
        if self.provider is None or self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._run, name="understanding",
                                        daemon=True)
        self._thread.start()
        return self

    def _run(self):
        while not self.stop_event.is_set():
            try:
                self._promote_deferred()
                item = self._queue.get(timeout=0.5)
                if item is None:
                    # 队列取空时返回 None（不抛异常），空闲回补就在这里触发。
                    self._maybe_retry_missing()
                    self._maybe_run_narrative()
                    continue
                with self._pending_lock:
                    # 出队即标记"已开始"：此后到达的新素材不会再被并入，
                    # 只能塌缩成该事件唯一一条跟进调用（否则结束帧会被吞掉）。
                    item["started"] = True
                    # 先记"处理中"再移出待处理表：wait_idle 不会在交接
                    # 瞬间误判为空闲。
                    with self._lock:
                        self._active += 1
                    self._pending.pop(item["event_id"], None)
            except Exception:  # noqa: BLE001
                # 队列空闲：正好用来回补"还没有描述"的事件。
                self._maybe_retry_missing()
                continue
            _failed = False
            try:
                self._understand(item)
            except Exception as exc:  # noqa: BLE001
                _failed = True
                with self._lock:
                    self._stats["failed"] += 1
                    self._stats["last_error"] = type(exc).__name__
            finally:
                with self._lock:
                    self._active -= 1
                # 第 54 轮：在途引用递减，并按需释放账目。
                # 失败时**不释放**（可能被补漏重试，累计损失必须留着）。
                _event_id = (item.get("event_id")
                             if isinstance(item, dict) else None)
                if _event_id is not None:
                    _refs = self._ledger_refs.get(_event_id, 0)
                    if _refs > 0:
                        self._ledger_refs[_event_id] = _refs - 1
                    self._release_ledger(_event_id, failed=_failed)
                    self._trim_ledgers()
            # 处理完一件就看一眼有没有漏下的（队列空时才会真正补）。
            self._maybe_retry_missing()

    def _maybe_retry_missing(self):
        """必要时回补"没有任何描述"的事件。

        为什么需要：队列满时任务会被丢弃（避免阻塞相机线程），
        那个事件就永远没有描述——这是**信息遗漏**，不能接受。
        描述可以晚到，但不能不到：这里用已落库的证据帧重新理解。

        三条约束：
        - 只在队列空闲时补，绝不与新任务抢模型；
        - 每事件尝试次数有上限，坏事件不会永久占用模型；
        - 已排队/正在处理的事件跳过，避免重复调用。
        """
        if self.provider is None or self.stop_event.is_set():
            return 0
        now = time.monotonic()
        if now - getattr(self, "_last_retry_at", 0.0) < self.retry_interval_s:
            return 0
        self._last_retry_at = now
        try:
            if self._queue.qsize() > 0:
                return 0
        except Exception:  # noqa: BLE001
            pass
        filled = 0
        try:
            store = EventStore(self.event_db)
        except Exception:  # noqa: BLE001
            return 0
        try:
            rows = store.conn.execute(
                "SELECT e.event_id, e.camera_id,"
                " (SELECT COUNT(*) FROM understanding_attempts a"
                "  WHERE a.event_id=e.event_id) AS attempts"
                " FROM events e"
                " WHERE NOT EXISTS (SELECT 1 FROM description_versions d"
                "  WHERE d.event_id=e.event_id)"
                " ORDER BY e.t_start DESC LIMIT ?",
                (self.retry_batch,)).fetchall()
        except Exception:  # noqa: BLE001
            store.close()
            return 0
        for row in rows:
            if filled >= self.retry_batch:
                break
            event_id = row["event_id"]
            if int(row["attempts"] or 0) >= self.retry_max_attempts:
                continue
            with self._pending_lock:
                busy = event_id in self._pending
            if busy:
                continue
            frame, evidence_id = self._stored_frame(store, event_id)
            if frame is None:
                continue
            if self.submit(event_id, frame,
                           evidence_refs=((evidence_id,) if evidence_id else ()),
                           stage="backlog"):
                filled += 1
        store.close()
        if filled:
            with self._lock:
                self._stats["recovered"] = (
                    self._stats.get("recovered", 0) + filled)
        return filled

    def _maybe_run_narrative(self):
        """队列空闲时给已闭合事件补一条叙事（回答“为什么/接下来”）。

        只在空闲时跑：叙事是“锦上添花”的推断，不能占用首版理解的算力。
        这也是延迟谱分层——事实按秒、叙事按分钟，不共用一个预算。
        """
        if not self.narrative_enabled or self.provider is None:
            return 0
        if self.stop_event.is_set():
            return 0
        now = time.monotonic()
        if now - self._last_narrative_at < 10.0:
            return 0
        self._last_narrative_at = now
        try:
            if self._queue.qsize() > 0:
                return 0
        except Exception:  # noqa: BLE001
            pass
        try:
            store = EventStore(self.event_db)
        except Exception:  # noqa: BLE001
            return 0
        try:
            rows = store.conn.execute(
                "SELECT event_id FROM events WHERE state='closed'"
                " AND EXISTS (SELECT 1 FROM description_versions d"
                "  WHERE d.event_id=events.event_id)"
                " AND NOT EXISTS (SELECT 1 FROM description_versions d2"
                "  WHERE d2.event_id=events.event_id"
                "  AND d2.payload LIKE '%\"layer\": \"narrative\"%')"
                " ORDER BY t_start DESC LIMIT 5").fetchall()
        except Exception:  # noqa: BLE001
            store.close()
            return 0
        done = 0
        for row in rows:
            event_id = row["event_id"]
            attempts = self._narrative_attempts.get(event_id, 0)
            if attempts >= 2:
                continue
            if self._run_narrative(store, event_id):
                done += 1
                break                     # 一次空闲只做一条，保持空闲优先
            self._narrative_attempts[event_id] = attempts + 1
        store.close()
        if done:
            with self._lock:
                self._stats["narratives"] = (
                    self._stats.get("narratives", 0) + done)
        return done

    def _run_narrative(self, store, event_id):
        """为一个事件生成叙事并入库；失败返回 False（不写半成品）。"""
        from .l3_narrative import (build_payload, build_prompt, parse_narrative,
                                   to_text)
        event = store.get_event(event_id)
        if event is None:
            return False
        versions = list(store.description_versions(event_id))
        if not versions:
            return False
        base = versions[-1]
        try:
            payload = __import__("json").loads(base["payload"] or "{}")
        except Exception:  # noqa: BLE001
            payload = {}
        facts = tuple(payload.get("object_facts") or ())
        frame, evidence_id = self._stored_frame(store, event_id)
        if frame is None:
            return False              # 没有证据帧就不编叙事
        window = (event["t_start"],
                  event["t_end"] or event["t_last"] or event["t_start"])
        prompt = build_prompt(window=window, facts=facts,
                              description=base["text"])
        try:
            result = self.provider.understand_frames(prompt, [frame], None)
        except Exception:  # noqa: BLE001
            return False
        text = (result.get("text") if isinstance(result, dict) else "") or ""
        narrative, problems = parse_narrative(text)
        if problems:
            # 缺段即不合格：不写一段无法质询的推断。
            return False
        # 第 76 轮：版本号不在事务外先算（并发写者会算出同一个号后撞
        # (event, version) 唯一键被静默去重）；交给 _append_description_version。
        # 第 69 轮：叙事版也是一条理解写入，同样要过缺口拦截。
        # 第 70 轮：叙事 to_text(三段) 只是抽取视图；判定用**模型全文** text，
        # 依据字段与命中词一起落库（这条路径手上一定有全文）。
        # 第 81 轮：缺口依据必须取自**本事件**的落库账目，不再读实例级的
        # `_last_gap_note`。那个字段是"最近一次跑过模型的事件"留下的缺口
        # 说明（写点见 _understand 的单次调用分支、_l3_runner、_reuse_l3），
        # 而补叙事是空闲线程按**另一个**事件 id 走的——直接读它等于拿别的
        # 事件的缺口给这条叙事做判定（跨事件错配）。
        # 取法全部落在 event_id 作用域内，只读、不新增共享态：
        #   1) 事件行 payload[LEDGER_PAYLOAD_KEY]：_apply_selection_snapshot
        #      写的冻结快照（释放/停机时落库），是事件收口后的最终累计值；
        #   2) 否则最新描述版本的 payload["selection"]：_persist_description
        #      写的同构账目，给"还没释放 / 旧库行"兜底；
        #   3) 两处都没有 = 这个事件没有缺口账目：传 None（无缺口依据），
        #      拦截不跑，绝不借用别的事件的缺口说明。
        _narr_ledger = None
        try:
            _event_payload = json.loads(event["payload"] or "{}")
        except Exception:  # noqa: BLE001
            _event_payload = {}
        if isinstance(_event_payload, dict):
            _narr_ledger = _event_payload.get(self.LEDGER_PAYLOAD_KEY)
        if not isinstance(_narr_ledger, dict):
            _narr_ledger = payload.get("selection")
        if not isinstance(_narr_ledger, dict):
            _narr_ledger = None
        # 账目在 → 由它渲染（无缺口时渲染成 ""，_gap_guard_basis 如实记
        # not_checked_no_gap）；账目缺失 → None（没有依据可说，也不冒充
        # "没有缺口"）。
        _gap_note_nr = (_render_gaps_for_prompt(_narr_ledger)
                        if _narr_ledger is not None else None)
        # 依据来源随叙事落库：no_ledger / no_gap / event_gaps。
        _gap_note_src_nr = ("no_ledger" if _narr_ledger is None
                            else ("event_gaps" if _gap_note_nr else "no_gap"))
        _narr_text = to_text(narrative)
        _guard_basis_nr = _gap_guard_basis(text, _narr_text,
                                          source=GAP_BASIS_MODEL_FULL,
                                          gap_note=_gap_note_nr)
        _narr_text, _blocked_nr = _guard_under_gap(
            _narr_text, _gap_note_nr, model_text=text)
        _narr_payload = dict(build_payload(narrative, self.model_ref),
                             gap_blocked_terms=list(_blocked_nr),
                             # 第 81 轮：缺口依据的来源一并落库，读库能回答
                             # "这条叙事的缺口判定从哪来"，不必再猜实例状态。
                             gap_note_source=_gap_note_src_nr,
                             # 第 71 轮：叙事模型全文的有界副本一并落库。
                             **(_bounded_model_text(text) or {}),
                             **_guard_basis_nr)

        def _build(write_version):
            return {"description_id": "desc:%s:v%d" % (event_id,
                                                       write_version),
                    "source": "vlm", "text": _narr_text,
                    "evidence_refs": ((evidence_id,) if evidence_id else ()),
                    "model_ref": self.model_ref,
                    "fingerprint": self._fingerprint(_narr_text),
                    "payload": _narr_payload}

        self._append_description_version(store, event_id, _build)
        return True

    @staticmethod
    def _stored_frame(store, event_id):
        """取该事件已落库的帧证据并解码；没有就返回 (None, None)。"""
        try:
            row = store.frame_evidence_for_event(event_id)
        except Exception:  # noqa: BLE001
            return None, None
        if row is None:
            return None, None
        try:
            import cv2
            import os
            base = os.path.dirname(os.path.abspath(store.path))
            full = os.path.join(base, row["path"])
            image = image_io.imread(full)
        except Exception:  # noqa: BLE001
            return None, None
        if image is None:
            return None, None
        return image, row["evidence_id"]

    def _understand(self, item):
        event_id = item["event_id"]
        # 第 53 轮：每次理解重置请求清单，避免并发/重试时沿用上一次的。
        self._last_request_manifest = None
        # 第 80 轮：L2 框回退计数（只在真的走回退时自增；读它可核「回退是否被用到」）。
        self._l2_box_fallback_counters = {}
        store = EventStore(self.event_db)
        try:
            event = store.get_event(event_id)
            if event is None:
                raise ValueError("event_missing")
            frames = item.get("frames") or (
                [item["frame"]] if item.get("frame") is not None else [])
            if not frames:
                raise ValueError("no_frames")
            facts = tuple(item.get("object_facts") or ())
            prompt = self.prompt
            policy_meta = None
            if self.policy:
                # 分层：底层条款 > 角色模板 > 用户需求 > 场所记忆。
                # 事实层按当前事件所属相机检索，只注入相关的几条。
                from .semantic_policy import build_policy
                memories = list(self.policy.get("memories") or [])
                if self.policy.get("facts_db"):
                    try:
                        from .venue_facts import as_memories
                        # event 是 sqlite3.Row：没有 .get()，直接取键会抛
                        # AttributeError 并被静默吞掉（实测导致记忆永远为空）。
                        try:
                            camera_id = event["camera_id"]
                        except (IndexError, KeyError, TypeError):
                            camera_id = None
                        memories = as_memories(
                            self.policy["facts_db"], camera_id=camera_id,
                            limit=int(self.policy.get("max_facts") or 5))
                    except Exception:  # noqa: BLE001
                        # 事实层失败不能阻断理解，但必须留痕，便于排查。
                        with self._lock:
                            self._stats["facts_error"] = (
                                self._stats.get("facts_error", 0) + 1)
                        memories = []
                # 第 35 轮：区分「角色模板已关闭」与「旧配置没写 role」。
                #   role_enabled 明确为 False → 传 None，build_policy 只出条款；
                #   其余（含旧配置缺键）→ 沿用原有取值，不静默改语义。
                if self.policy.get("role_enabled") is False:
                    role_arg = None
                else:
                    role_arg = self.policy.get("role") or "guard"
                prompt, policy_meta = build_policy(
                    role_arg,
                    user_requirements=self.policy.get("requirements"),
                    memories=memories,
                    venue_note=self.policy.get("venue_note"))
            elif self.structured_prompt:
                from .understanding_extra import PROMPT as STRUCTURED_PROMPT
                prompt = STRUCTURED_PROMPT
            if facts:
                # 把 L1 检出的明确对象注入提示词，减少模型盲猜。
                prompt = prompt + " 已知检测到的对象：" + "、".join(facts) + "。"
            # 习惯化命中：直接复用人工确认过的描述，跳过模型调用。
            # 命中来源必须标注，不能冒充本次模型输出。
            pipeline = getattr(self, "enhancement", None)
            # 第 66 轮：材料保留降级必须在**任何**早退路径之前记录。
            # 此前它写在下方的习惯化早退之后，于是习惯化命中时这条 gap
            # **永远不写**——那是静默降级（覆盖率漏洞，不是有意设计）。
            # 现在提到最前面：无论后面走习惯化、增强链还是单次调用，
            # 该记的缺口都记上。
            _retention_gap = getattr(self, "retention_degraded_gap", None)
            if _retention_gap:
                _gap_ledger = self._ledger_for_event(event_id)
                if _gap_ledger is not None:
                    self.record_gap(event_id, _gap_ledger,
                                    kind="material_retention_degraded",
                                    detail={"reason": str(_retention_gap)})
            cached = (None if pipeline is not None and pipeline.enabled else
                      self._habituation_hit(event, frames, facts))
            if cached is not None:
                # 契约的 source 白名单是
                # initial_observation/pattern/vlm/human；习惯化属于
                # “模式复用”，用 pattern 表达，并另记 habituation_hit 标记。
                # 第 71 轮：_habituation_hit 现在返回 {text, model_full_text,...}。
                # 但旧调用方/测试仍可能返回纯字符串——两种形态都要接住：
                # 纯字符串没有全文，就走 stored_text_only（不猜、不顶替）。
                if isinstance(cached, dict):
                    _cached_text = cached.get("text") or ""
                    _cached_full = cached.get("model_full_text") or ""
                else:
                    _cached_text = cached if isinstance(cached, str) else str(cached)
                    # 命中文本是 _HabituationText 时它自带条目全文；被打了
                    # 桩、只返回普通字符串时取不到 → stored_text_only。
                    # 打桩文本绝不会被当成模型全文。
                    _cached_full = getattr(cached, "model_full_text", "") or ""
                _cached_from_cache = bool(_cached_full)
                self._persist_description(
                    store, event_id, item, _cached_text, frames, facts,
                    source="pattern",
                    extra_payload={"habituation_hit": True},
                    model_text=_cached_full,
                    model_text_from_habituation=_cached_from_cache)
                return
            # L1 → L2 → L3 → L4：L1 交接对象是慢系统的唯一入口；快系统
            # 这一轮没看到可用关键帧时 build_l1_handoff 返回 None，这里就
            # 只剩一次全景调用（等价于"不进增强链"），绝不空跑 L2/L4。
            observations = self._observations_of(store, event_id)
            # 对象框必须由 L1 一并带上：L2 关系推理与拆图都依赖它。此前
            # 只读不写，导致 L2 永远拿不到框（已实测）。
            # 第 50 轮：框只取**最新帧那一帧**的观察。
            # 此前把事件内所有观察按 object_ref 归并成一个代表框，
            # 对象移动后旧框会套到新画面上。
            latest_frame = frames[-1] if frames else None
            # 第 51 轮：框必须取自**同一整帧**的全部目标观察。
            # 生产里 observation.frame_id 是 "{camera}:obj:{track}:{ms}"，
            # 每个目标各不相同；拿单条观察的 frame_id 去筛，只会命中 1 个
            # 目标、丢掉同帧其余目标。这里按 (camera, run, 采样时刻) 归组。
            (boxes_px, box_labels, box_confidences,
             box_source, _frame_match, _box_kind) = _boxes_for_handoff(
                item, observations, latest_frame, event)
            # 第 52 轮：把取到的框**写回对应的逐帧记录**。
            # 否则记录的 boxes_px 永远是空的，落库与请求边界都看不到
            # 这一帧到底用了哪些框——账目就成了空壳。
            # 第 53 轮：把匹配状态按事实判定后写回记录：
            #   取到框          -> confirmed
            #   事件有观察但非此帧 -> unmatched
            #   事件没有任何观察   -> unknown（不能声称确认无对象）
            # 只看**对象**观察：motion 观察存在不等于"有对象证据"。
            # 第 54 轮：匹配状态直接来自**那一次统一匹配**的结果，
            # 不再用"事件里有没有 object 观察"另行推断——推断会与匹配分叉。
            _match_status = _match_status_of(_frame_match, boxes_px,
                                            observations)
            _attach_boxes_to_records(item, boxes_px, box_labels,
                                     box_confidences, box_source,
                                     latest_frame,
                                     match_status=_match_status,
                                     match_info=_frame_match,
                                     box_kind=_box_kind)
            # L1 预算在入口处统一生效（有没有增强链都一样）：超出预算的帧
            # 一律不送模型——预算只写进记录不落实就是自欺。
            budget = self._effective_budget()
            self.l1_budget = budget
            # 第 53 轮：帧与逐帧记录一起取，并把本轮选材账目并入累计账目。
            (_handoff_frames_list, _handoff_records,
             _handoff_report) = _handoff_material(
                item, frames, facts, budget, event_id, event)
            _ledger = item.get("selection_ledger")
            if _ledger is None:
                from .l1_material import SelectionLedger
                _ledger = SelectionLedger()
                item["selection_ledger"] = _ledger
            if _handoff_report is not None:
                self._ledger_append(event_id, _ledger,
                                    stage=item.get("stage", "onset"),
                                    report=_handoff_report,
                                    kept_frames=_handoff_records)
                # 第 61 轮（C3）：**预算不足**要留下事件作用域缺口。
                # 判据：本轮有候选被预算/重复淘汰（report 里 dropped 非空），
                # 说明这批材料没能全部进入理解。候选淘汰本身是正常记账，
                # 但只要发生过淘汰，就不允许把这次理解说成"完整的"。
                _dropped_now = (_handoff_report.get("dropped") or ())
                if _dropped_now:
                    _ledger.budget_gaps += 1
                    self.record_gap(event_id, _ledger,
                                    kind="budget_insufficient",
                                    detail={"dropped": len(_dropped_now),
                                            "budget": _handoff_report.get(
                                                "budget")})
            handoff = build_l1_handoff(
                event_id=event_id, camera_id=event["camera_id"],
                run_id=event["run_id"], config_version=self.config_version,
                # 第 51/53 轮：帧来自**逐帧记录**，并把记录本身带进 handoff。
                frames=_handoff_frames_list,
                frame_records=_handoff_records,
                missing_frames=item.get("missing_frames") or (),
                observed_at=item.get("observed_at"),
                stage=item.get("stage", "onset"),
                observations=observations,
                object_facts=facts,
                boxes_px=boxes_px,
                labels=box_labels,
                confidences=box_confidences,
                priority=item.get("priority") or 0,
                budget=budget,
                evidence_refs=item.get("evidence_refs") or ())
            l4_result = None
            l2_summary = None
            l3_text = None
            model_output = None
            # 每事件成本字段：本轮调用规模与分层耗时（估算口径见
            # _estimate_call_cost；估算不是计量，但必须有据可查）。
            self._last_l3_cost = None
            self._last_layer_timings = None
            self._last_l3_fingerprint = None
            self._last_l3_reuse = None
            # 第 67 轮：缺口提示必须按事件重置（否则会把上一个事件的缺口
            # 带给下一个事件——那正是"错配"的一种）。
            self._last_gap_note = None
            if handoff is not None and pipeline is not None and pipeline.enabled:
                # 第 56 轮：把事件账目显式交给 L3 末端重选记账（不用类级
                # 中间变量，避免多事件并发时把损失记到别的事件上）。
                self._l3_event_ledger = item.get("selection_ledger")
                # 第 58 轮：同时注入事件 ID，供去重键区分事件
                self._l3_event_id = event_id
                try:
                    (l4_result, l2_summary, l3_text,
                     model_output) = self._run_layers(
                        store, event, event_id, item, handoff, prompt)
                finally:
                    self._l3_event_ledger = None
                    self._l3_event_id = None
            if l3_text is None:
                # 没有增强链（或增强链没跑起来）：单次全景理解就是最终文本。
                # 第 59 轮：交接阶段保留的是**材料预算**（比发送预算宽），
                # 这里必须再按发送预算收紧——否则没有增强链时会一次送
                # 太多帧，预算就不再真正生效。
                _send_limit = max(
                    1, int(getattr(self.l1_budget, "max_frames", 3) or 3))
                _call_frames_raw = (handoff.frames if handoff is not None
                                    else frames)
                call_frames = list(_call_frames_raw)[-_send_limit:]
                # 第 67 轮：没有增强链时也只有这一次调用——缺口同样要传，
                # 否则"缺口未传到理解侧"在最常见的单次调用路径上仍然成立。
                _gap_note = _render_gaps_for_prompt(
                    item.get("selection_ledger")
                    if isinstance(item, dict) else None)
                if _gap_note:
                    prompt = prompt + _gap_note
                    self._last_gap_note = _gap_note
                self._last_l3_cost = _estimate_call_cost(
                    prompt, call_frames, self.model_ref)
                # 第 53 轮：即便如此也要建请求清单——请求旁必须有来源。
                # 记录来自 handoff（有则用），没有就如实标未知。
                from .l1_material import (FrameFact as _FrameFact,
                                          build_request_manifest as _build_rm)
                _records = list(getattr(handoff, "frame_records", ()) or ())
                if len(_records) != len(call_frames):
                    _records = [_FrameFact(frame) for frame in call_frames]
                self._last_request_manifest = _build_rm(
                    _records, (),
                    upstream_records=list(getattr(handoff, "frame_records",
                                                  ()) or ()))
                started = time.monotonic()
                model_output = self._call_model_once(
                    prompt, call_frames,
                    frames_meta=self._last_request_manifest["images"])
                self._last_layer_timings = {"l3": round(
                    (time.monotonic() - started) * 1000.0, 1)}
                l3_text = self._extract_text(model_output)
                if not l3_text:
                    raise ValueError("empty_description")
                # 第 70 轮：单次全景调用也要留下本事件模型全文，
                # 供同事件的后续版本（习惯化早退 / L4 终版）做全文判定。
                self._last_model_output = model_output
                self._last_model_output_event = event_id
            # 结构化输出按**模型原文**解析：L4 的整理文本是我们自己拼的，
            # 拿它去当模型输出解析会把本地规则当成模型结论。
            text = l3_text
            # 结构化提示词下，同一次调用还会带回人数/姿态/关系。
            # 解析失败就退回原文，绝不把猜测写进结构化字段。
            structured = None
            structured_problems = []
            attention = None
            if policy_meta is not None and self._last_l3_reuse is None:
                # 策略层：一次调用同时给描述与“是否需要关注”。
                from .semantic_policy import parse_output as _parse_policy
                from .understanding_extra import extract_people
                parsed = _parse_policy(text)
                structured_problems = list(parsed["problems"])
                if not structured_problems and parsed["description"]:
                    # 第 40 轮：两段文本语义不同，抽取必须分开用。
                    #   objects_text —— 通用对象（人/车/动物/货物…），只存不解析；
                    #   people_text  —— 人物专属子句，**只有它**能进人物抽取。
                    # 此前把 objects_text 喂给 extract_people，导致「纸箱 1 个」
                    # 被数成 1 人、「狗 1 只趴卧」让姿态得出"躺"并触发人物
                    # 高危姿态兜底（与真实的人躺卧无法区分）。
                    objects_text = (parsed.get("objects_text")
                                    or parsed["description"])
                    people_text = (parsed.get("people_text")
                                   or parsed.get("people_source")
                                   or "")
                    count, postures = extract_people(people_text)
                    structured = {
                        "description": parsed["description"],
                        # 旧字段语义仍是"人"：只从人物子句抽取，抽不到就是 None/[]。
                        "people_count": count,
                        "postures": postures,
                        "posture": (postures[0] if len(postures) == 1
                                    and count == 1 else None),
                        "relations": parsed["relations"],
                        # 通用对象文本完整保留（不因人物字段干净而丢信息）。
                        "objects_text": objects_text,
                        # 标注人物信息来源，便于事后分辨"人："行还是"对象："行切出。
                        "people_source": parsed.get("people_source"),
                    }
                    # 关键：模型说“不用关注”也可能与画面事实冲突（实测
                    # “人倒在地上”被判为不关注）。用确定性规则兜底，只升不降。
                    from .semantic_policy import enforce as _enforce
                    guarded = _enforce(parsed, structured,
                                       (policy_meta or {}).get("role"))
                    attention = {
                        "attend": guarded["attend"],
                        "level": guarded["level"],
                        "category": guarded["category"],
                        "basis": guarded["basis"],
                        "unknown": guarded["unknown"],
                        "enforced_by": guarded.get("enforced_by") or [],
                    }
                    text = parsed["description"]
            elif self.structured_prompt and self._last_l3_reuse is None:
                from .understanding_extra import parse as _parse_extra
                candidate, structured_problems = _parse_extra(text)
                if not structured_problems and candidate.get("description"):
                    structured = candidate
                    text = candidate["description"]
            # 第 53 轮：把本次**最终请求清单**挂到 item，随描述一起落库。
            item["final_request"] = self._last_request_manifest
            # 实际产出描述的模型可能与固定值不同（云端失败回退到本地时）。
            # 记录必须反映真实来源，不能一律写成配置里的那个。
            effective_ref = self.model_ref
            if isinstance(model_output, dict) and model_output.get("model_ref"):
                effective_ref = model_output["model_ref"]
            # 第 76 轮：版本号改由 _append_description_version 在写事务里现取；
            # 此前在这里用 len(description_versions)+1，并发写者会算出同一个号，
            # 撞 (event, version) 唯一键后被静默去重（且照样记账成功）。
            # 第 68 轮：**写入前**拦截。有覆盖缺口时，确定结论必须在落库前被拦住，
            # 而不是只在提示词里"请模型别这么说"——那只是请求，不是系统保证。
            # 最小改写：保留模型原文，追加缺口声明，并记下命中词供审计。
            _gap_note_for_block = getattr(self, "_last_gap_note", None)
            # 第 69 轮：判定在**完整模型全文**上做（model_text），
            # 改写只落在要入库的 text 上——结构化抽取会丢掉「不确定/依据」
            # 等字段，只看 text 会漏拦依据里的断言。
            # 第 70 轮：判定依据随 payload 落库（model_text_available /
            # gap_guard_basis），让“全文判过”与“只看了落库文本”不再同形。
            _model_text_guard = self._extract_text(model_output)
            _guard_source_terms = (GAP_BASIS_MODEL_FULL if _model_text_guard
                                   else None)
            if not _model_text_guard:
                # L3 复用/降级时没有模型对象，只剩 L3 文本（它来自模型或
                # 确认过的复用条目）——如实标来源，不冒充“模型全文”。
                _model_text_guard = l3_text or ""
                _guard_source_terms = (GAP_BASIS_L3_TEXT
                                       if _model_text_guard else None)
            _guard_basis_terms = _gap_guard_basis(
                _model_text_guard, text, source=_guard_source_terms,
                gap_note=_gap_note_for_block)
            text, _blocked_terms = _guard_under_gap(
                text, _gap_note_for_block, model_text=_model_text_guard)
            _payload_terms = {"frame_count": len(frames),
                         "object_facts": list(facts),
                         "stage": item.get("stage", "onset"),
                         # 第 52 轮：累计选材账目 + 最终源帧身份落库。
                         # 只存在于 helper 或类级单例都不算落地。
                         **_selection_payload(item, frames),
                         # 若这一版同时覆盖了开始与结束（闭合帧并入开始任务），
                         # 必须标出来：否则读的人会以为只有开始帧。
                         "covers_close": bool(item.get("merged_close")),
                         # 缺失帧位如实记录：方案要求前帧缺失必须标注。
                         "missing_frames": list(
                             item.get("missing_frames") or ()),
                         "kind": self.classify_text(text),
                         # 第 68 轮：缺口下被拦的确定结论措辞（可审计，空列表=没拦）。
                         "gap_blocked_terms": list(_blocked_terms),
                         # 第 70 轮：这次判定拿的是模型全文还是落库文本。
                         **_guard_basis_terms,
                         # 第 71 轮：模型全文的有界副本（确认入习惯化时带走）。
                         **(_bounded_model_text(_model_text_guard) or {}),
                         # 结构化产出：人数/姿态/关系。没有解析成功就是 None，
                         # 读取方不能把缺失当成"没有这些人"。
                         "structured": structured,
                         "structured_problems": list(structured_problems),
                         # 模型给出的关注判断。它是**建议**，不是告警：
                         # 是否真的告警仍由规则与人确认决定。
                         "attention": attention,
                         "habituation_hit": bool(self._last_l3_reuse),
                         "l3_material_fingerprint": self._last_l3_fingerprint,
                         "l3_reuse": self._last_l3_reuse,
                         # 慢系统分层记录：哪几层真的参与了、L2 有没有被跳过。
                         # 这是"降级也必须留痕"的落点，不是可选装饰。
                         "layers": self._layer_payload(handoff, l2_summary),
                         "policy": ({"role": policy_meta.get("role"),
                                     "policy_version": policy_meta.get(
                                         "policy_version"),
                                     "memories": policy_meta.get("memories")}
                                    if policy_meta else None)}

            def _build(write_version):
                # description_id 随真正写入的版本号走（并发下不能沿用陈旧号）。
                return {"description_id": "desc:%s:v%d" % (event_id,
                                                           write_version),
                        "source": ("pattern" if self._last_l3_reuse
                                   else "vlm"),
                        "text": text,
                        "evidence_refs": item["evidence_refs"],
                        "model_ref": effective_ref,
                        "fingerprint": self._fingerprint(text),
                        "payload": _payload_terms}

            version = self._append_description_version(store, event_id, _build)
            if version is None:
                raise DescriptionVersionConflict(
                    "event %s: 描述版本回调没有产出写入内容" % (event_id,))
            self._publish_description(event_id, version)
            self._notify_attention(store, event, event_id,
                                   "desc:%s:v%d" % (event_id, version),
                                   text, attention)
            store.record_understanding_attempt(
                "att:%s:%d" % (event_id, int(time.time() * 1000)),
                event_id, "ok", model_ref=effective_ref)
            if l4_result is not None:
                # L4 是慢系统的出口：整理结果必须真的推出去，而不只是
                # 停在内存里（旧实现只推事实，用户看不到整理后的内容）。
                self._publish_l4(store, event, event_id, l4_result,
                                 l2_summary)
        except Exception as exc:
            # 第 64 轮：L3 失败（超时/断网/解析失败）必须在**事件账目**留缺口。
            # 此前只记 attempts=failed，账目仍是 complete=True 且 gaps 为空——
            # 事后读事件库看不出"这次理解根本没成功"。
            # 缺口写在事件作用域（不伪造描述），reason 用固定码便于审计。
            try:
                _fail_ledger = self._ledger_for_event(event_id)
                if _fail_ledger is not None:
                    _kind = "l3_" + type(exc).__name__.lower()
                    self.record_gap(event_id, _fail_ledger, kind=_kind,
                                    detail={"error": type(exc).__name__,
                                            "detail": _failure_detail(exc)})
                    self._persist_ledger_now(event_id)
            except Exception:  # noqa: BLE001
                pass
            self._record_attempt(event_id, "failed", _failure_detail(exc))
            raise
        finally:
            store.close()

    def _habituation_hit(self, event, frames, facts):
        """查习惯化缓存；命中返回文本，未命中返回 None（不猜）。

        第 71 轮：返回值是 **str 子类** _HabituationText，除文本外还带该
        条目的**模型全文**（model_full_text）。为什么是子类而不是 dict：
        这个方法的既有契约就是「返回文本」，调用方与用例都按字符串比较，
        换成 dict 等于悄悄改掉对外形状（本轮实测：缓存复用与 p69 缺口
        用例立刻失败）。子类在 isinstance/相等比较上仍是字符串，
        需要全文的判定侧用 getattr(cached, "model_full_text", "") 取。
        """
        cache = getattr(self, "habituation", None)
        if cache is None or not frames:
            return None
        try:
            from .p4_habituation import (motion_grid_signature, pattern_key,
                                         scene_baseline_hash)
            baseline = scene_baseline_hash(frames[-1])
            grid = motion_grid_signature([])
            classes = tuple(str(item).split("×")[0]
                            for item in facts if isinstance(item, str))
            key = pattern_key(camera_id=event["camera_id"],
                              baseline_hash=baseline,
                              grid_signature=grid, classes=classes,
                              model_ref=self.model_ref)
            if key is None:
                return None
            hit = cache.get(key)
            if not hit:
                return None
            # 经验复用必须再核对事实指纹：同一个场景键下，
            # “有人躺着”与“有人站着”不是同一件事，不能复用同一结论。
            from .experience import can_reuse
            # 缓存条目必须带事实指纹；没有指纹就**不复用**（宁可重新理解），
            # 否则“核对”只是摆设，会把不同情形套用同一结论。
            if not (hit or {}).get("fact_signature"):
                with self._lock:
                    self._stats["experience_rejected"] = (
                        self._stats.get("experience_rejected", 0) + 1)
                return None
            # 当前事件的事实指纹：命中条目必须与**这一次**的情形一致。
            # 注意此时还没有模型输出（正是要靠经验省掉这次调用），
            # 所以只能基于已知对象事实计算——条目侧也按同样规则生成。
            from .experience import fact_signature
            current = fact_signature(None, facts)
            if not can_reuse(hit, signature=current):
                with self._lock:
                    self._stats["experience_rejected"] = (
                        self._stats.get("experience_rejected", 0) + 1)
                return None
            from .experience import record_reuse
            record_reuse(hit)
            with self._lock:
                self._stats["experience_hits"] = (
                    self._stats.get("experience_hits", 0) + 1)
            # 第 71 轮：条目里带模型全文时一并带到返回值上，让
            # _persist_description 能做同级判定；旧条目（落盘回查/确认时
            # 没有全文）只有 text，命中侧会如实标 stored_text_only——
            # 不是“系统保证已收口”。
            text = _HabituationText(hit["text"])
            text.model_full_text = hit.get("model_full_text") or ""
            text.model_full_text_truncated = bool(
                hit.get("model_full_text_truncated"))
            text.model_full_text_chars = hit.get("model_full_text_chars")
            return text
        except Exception:  # noqa: BLE001
            return None

    def _same_event_model_text(self, event_id):
        """本事件上一轮已经拿到的模型全文；跨事件一律不取（第 70 轮）。

        为什么必须核对事件号：_last_model_output 是实例级字段，上一个事件
        的全文留在内存里是常态（同一 worker 串行处理多个事件）。直接拿它做
        判定，等于用**别的事件**的模型文本判这个事件——那不是“全文判定”，
        是跨事件错配。事件号不匹配时返回空串，由调用方如实标
        model_text_available=False。
        """
        try:
            if getattr(self, "_last_model_output_event", None) != event_id:
                return ""
            return self._extract_text(getattr(self, "_last_model_output", None))
        except Exception:  # noqa: BLE001
            return ""

    def _append_description_version(self, store, event_id, build, *,
                                    attempts=None):
        """落一版描述；版本号在**同一个写事务**里现取现写（第 76 轮）。

        为什么不能在外面先算好版本号：并发的两个写者都会算出同一个号，
        后到的那条撞 (event, version) 唯一键，由 INSERT OR IGNORE 静默吃掉，
        调用方又照常记一次成功——丢版被记成写入成功。这里把
        「取 MAX(version)+1」与「插入」放进同一个 BEGIN IMMEDIATE：写入被
        串行化，版本号不可能重复；万一仍撞键（有别的写者不守这条），就
        重新取号重试，超过 VERSION_CONFLICT_RETRIES 次抛
        DescriptionVersionConflict——**显式失败，不静默丢版**。

        build 是回调：build(version) -> dict 或 None（None = 这一版不写）。
        dict 必须含 source / text，可选 uncertainty / evidence_refs /
        model_ref / fingerprint / payload / description_id。回调必须无副作用，
        因为它在重试时会被再调一次（version 每次都是新取的）。
        """
        limit = (VERSION_CONFLICT_RETRIES if attempts is None
                 else max(1, int(attempts)))

        def _write(version):
            spec = build(version)
            if spec is None:
                return None
            description_id = (spec.get("description_id")
                              or "desc:%s:v%d" % (event_id, version))
            written = store.add_description(
                description_id, event_id, version, spec["source"],
                spec["text"], spec.get("uncertainty") or "low",
                evidence_refs=spec.get("evidence_refs") or (),
                model_ref=spec.get("model_ref") or self.model_ref,
                fingerprint=(spec.get("fingerprint")
                             or self._fingerprint(spec["text"])),
                t_created=time.time(), payload=spec.get("payload"),
                commit=False)
            if not written:
                return None
            with self._lock:
                self._stats["ok"] += 1
                if spec["source"] == "pattern":
                    self._stats["habituation_hits"] = (
                        self._stats.get("habituation_hits", 0) + 1)
            return version

        if store.conn.in_transaction:
            # 调用方已在事务里：不另开事务、不自己重试（会打断调用方的
            # 原子边界）。只按库内最大版本写一次，撞键如实抛。
            version = _next_description_version(store, event_id)
            if _write(version) is not None:
                return version
            with self._lock:
                self._stats["description_version_conflicts_unresolved"] = (
                    self._stats.get("description_version_conflicts_unresolved",
                                    0) + 1)
            raise DescriptionVersionConflict(
                "event %s: 已在外层事务内，v%d 撞 (event, version) 唯一键"
                % (event_id, version))
        for _attempt in range(limit):
            try:
                store.conn.execute("BEGIN IMMEDIATE")
            except BaseException:
                if store.conn.in_transaction:
                    store.conn.rollback()
                raise
            try:
                version = _next_description_version(store, event_id)
                if _write(version) is not None:
                    store.conn.commit()
                    return version
            except BaseException:
                if store.conn.in_transaction:
                    store.conn.rollback()
                raise
            # 撞键：回滚后重新取号再来。
            store.conn.rollback()
            with self._lock:
                self._stats["description_version_conflicts"] = (
                    self._stats.get("description_version_conflicts", 0) + 1)
        with self._lock:
            self._stats["description_version_conflicts_unresolved"] = (
                self._stats.get("description_version_conflicts_unresolved",
                                0) + 1)
        raise DescriptionVersionConflict(
            "event %s: 连续 %d 次取号仍撞 (event, version) 唯一键"
            % (event_id, limit))

    def _persist_description(self, store, event_id, item, text, frames, facts,
                             *, source="vlm", extra_payload=None,
                             model_text=None,
                             model_text_from_habituation=False):
        """写入一条描述版本；source 区分模型输出与习惯化复用。

        第 70 轮：新增 model_text（可选）。这条路径的 text 来源是习惯化缓存
        条目（p4_habituation.put 存的是**已落库文本**，不是模型全文）或叙事
        复用，手上通常没有模型全文。有全文就按全文判定；没有就如实记
        model_text_available=False / gap_guard_basis=stored_text_only，
        绝不把“只看了落库文本”说成“全文判定过”。

        第 71 轮（选 a：让习惯化拿到同级全文）：
          - 描述落库时把模型全文的**有界副本**写进 payload（model_full_text，
            上限 MODEL_FULL_TEXT_MAX_CHARS，超限置 model_full_text_truncated）；
          - 人工确认入习惯化时，server.convergence_confirm_description 把这个
            副本随 extra 存进缓存条目；_habituation_hit 命中时连 model_text
            一起返回；
          - 于是**新条目**能走 model_full_text（来源记 model_full_text_source
            =habituation_entry）；**旧条目**（落盘回查/确认时没有全文）仍然只能
            stored_text_only——系统保证对这类旧条目**未收口**，不得写成同级判定。
        model_text_from_habituation 只影响来源标注，不改变判定逻辑。

        第 76 轮：版本号不再在这里算。此前是 len(description_versions)+1，
        并发写者会算出同一个号，撞 (event, version) 唯一键后被静默去重，
        而调用方照常记一次成功——丢版被记成写入成功。现在交给
        _append_description_version 在写事务里现取现写。
        """
        payload = {"frame_count": len(frames),
                   "object_facts": list(facts),
                   "stage": item.get("stage", "onset"),
                   "kind": self.classify_text(text)}
        # 第 52 轮：把**累计**选材账目写进真实落库记录。
        # 只存在于 helper.report() 或类级单例都不算落地：
        # 前者进程结束即丢，后者多事件并发会互相覆盖。
        _ledger = item.get("selection_ledger") if isinstance(item, dict) else None
        if _ledger is not None:
            try:
                payload["selection"] = _ledger.as_dict()
            except Exception:  # noqa: BLE001
                payload["selection"] = {"error": "ledger_serialize_failed"}
        # 最终送入的源帧身份（与 provider 请求一一对应）
        _source_frames = item.get("source_frames") if isinstance(item, dict) else None
        _records = item.get("frame_facts") if isinstance(item, dict) else None
        if _records:
            # 第 62 轮：把框来源与匹配状态一并落库——否则"前向携带"的框
            # 在库里看起来和"同帧匹配"一模一样，无法区分（也就不算诚实标注）。
            # 第 64 轮：逐帧 match_status 不得留空（此前多数为 None，读的人会
            # 误读成"没判过"）；质量元数据一并落库，让亮度/红外/低照度
            # 能直接从描述判断。
            payload["source_frames"] = [
                {"source_id": getattr(rec, "frame_id", None),
                 "observed_at": getattr(rec, "observed_at", None),
                 "camera_id": getattr(rec, "camera_id", None),
                 "run_id": getattr(rec, "run_id", None),
                 "facts": list(getattr(rec, "facts", ()) or ()),
                 "n_boxes": len(getattr(rec, "boxes_px", ()) or ()),
                 "labels": list(getattr(rec, "labels", ()) or ()),
                 "box_source": getattr(rec, "box_source", None),
                 # 第 79 轮：覆盖前的来源（区分「走过 boxed_tail 写入路径」）
                 "box_source_pre": getattr(rec, "box_source_pre", None),
                 # 第 78 轮：像素框本身也落库（读库就能核对框是什么，
                 # 而不是只有一个 n_boxes 计数）。归一化框不进这里——
                 # 它是检测原始值，已在 observations.payload 里。
                 "boxes": [list(float(v) for v in box) for box in
                           (getattr(rec, "boxes_px", ()) or ())],
                 "confidences_px": [float(c) for c in
                                    (getattr(rec, "confidences", ()) or ())],
                 "match_status": _frame_status_of(rec),
                 "match_rule": getattr(rec, "match_rule", None),
                 "match_delta_ms": getattr(rec, "match_delta_ms", None),
                 "quality": _frame_quality_of(rec),
                 "capture_batch": getattr(rec, "capture_batch", None),
                 "frame_seq": getattr(rec, "frame_seq", None),
                 "frame_seq_source": getattr(rec, "frame_seq_source", None),
                 "source_id_kind": getattr(rec, "source_id_kind", None),
                 "close_at_stream_end": getattr(rec, "close_at_stream_end", None),
             "close_source": getattr(rec, "close_source", None),
             "boxed_frame_objects": getattr(rec, "boxed_frame_objects", None),
             "boxed_source": getattr(rec, "boxed_source", None),
                 # 第 73 轮（条线 D）：前向沿用的判据来源落库（非沿用帧 None）
                 "carry_basis": getattr(rec, "carry_basis", None),
                 "carry_match_rule": getattr(rec, "carry_match_rule", None),
                 "carry_from_frame_seq": getattr(rec, "carry_from_frame_seq",
                                              None),
                 "frame_key_v2": (frame_key_label_v2(frame_key_v2(
                     getattr(rec, "camera_id", None),
                     getattr(rec, "capture_batch", None),
                     getattr(rec, "frame_seq", None)))
                     if getattr(rec, "frame_seq", None) is not None else None),
                 "reason": getattr(rec, "reason", None)}
                for rec in _records]
        elif _source_frames:
            payload["source_frames"] = [
                entry for entry in (_complete_source_frame(sf)
                                    for sf in _source_frames)
                if entry is not None]
        if extra_payload:
            payload.update(extra_payload)
        # 第 69 轮：习惯化复用/叙事复用同样要过缺口拦截。
        # 这条路径的 text 是"人工确认过的描述"，同样可能含有缺口下的确定结论；
        # 早退路径漏拦 = 系统保证不成立。
        # 缺口提示优先用本轮已渲染的那份；没有时（例如习惯化在调用模型**之前**
        # 就早退了，prompt 根本还没组装）从事件账目现算——否则这条路径的
        # 拦截会因为"没机会渲染 prompt"而永远不生效。
        _gap_note_pd = getattr(self, "_last_gap_note", None)
        if not _gap_note_pd:
            _gap_note_pd = _render_gaps_for_prompt(
                item.get("selection_ledger") if isinstance(item, dict) else None)
        # 第 70 轮：判定依据必须落库（见 _gap_guard_basis）。
        # 第 71 轮：优先级 = 调用方给的全文（含习惯化条目自带的模型全文）
        #            → 同一事件上一轮已拿到的全文
        #            → 只有落库文本（如实标 stored_text_only）。
        # model_full_text_source 记录**文本从哪来**：同样是 model_full_text，
        # "same_event" 与 "habituation_entry" 的可追溯性不同，读库要能分开。
        _model_text_pd = model_text if isinstance(model_text, str) else ""
        _guard_source_pd = None
        _full_text_source = None
        if _model_text_pd.strip():
            _guard_source_pd = GAP_BASIS_MODEL_FULL
            _full_text_source = ("habituation_entry"
                                 if model_text_from_habituation
                                 else "caller")
        else:
            _model_text_pd = self._same_event_model_text(event_id)
            if _model_text_pd:
                _guard_source_pd = GAP_BASIS_MODEL_FULL
                _full_text_source = "same_event"
        _guard_basis_pd = _gap_guard_basis(
            _model_text_pd, text, source=_guard_source_pd,
            gap_note=_gap_note_pd)
        payload.update(_guard_basis_pd)
        if _full_text_source:
            payload["model_full_text_source"] = _full_text_source
        # 全文有界副本随描述落库：确认入习惯化缓存时要带走它，
        # 命中侧才有同级文本可判（见 server.convergence_confirm_description）。
        _bounded_full_pd = _bounded_model_text(_model_text_pd)
        if _bounded_full_pd:
            payload.update(_bounded_full_pd)
        text, _blocked_pd = _guard_under_gap(text, _gap_note_pd,
                                            model_text=_model_text_pd)
        # 无论拦没拦都写该字段：空列表 = "检查过但没命中"，
        # 缺键 = "这条路径压根没检查"——两者必须可区分。
        payload["gap_blocked_terms"] = list(_blocked_pd)
        if _blocked_pd:
            payload["kind"] = self.classify_text(text)

        def _build(write_version):
            # 版本号由 _append_description_version 在写事务里现取现给；
            # description_id 与 payload 都用**真正要写的那个号**，不再用
            # 事务外算出来的陈旧值（并发下它会重复）。
            return {"description_id": "desc:%s:v%d" % (event_id,
                                                       write_version),
                    "source": source, "text": text,
                    "evidence_refs": item.get("evidence_refs") or (),
                    "model_ref": self.model_ref,
                    "fingerprint": self._fingerprint(text),
                    "payload": payload}

        version = self._append_description_version(store, event_id, _build)
        if version is None:
            # 回调返回 None 只发生在“这一版不该写”的路径上；本路径总是写，
            # 真出现就说明有 bug，宁可显式失败也不假装成功。
            raise DescriptionVersionConflict(
                "event %s: 描述版本回调没有产出写入内容" % (event_id,))
        self._publish_description(event_id, version)

    def _observations_of(self, store, event_id):
        """事件的 object 观察行（必须带 payload：拆图要归一化框，不能只取
        object_ref，否则拆图永远拿不到框——已实测）。"""
        try:
            # 第 50 轮：补 frame_id / observed_at —— 没有它们就无法判断
            # "这个框属于哪一帧"，下游只能把事件内所有框配给最新画面。
            # 第 51 轮：再补 camera_id / run_id —— 逐帧归属要按整帧
            # (相机, 批次, 采样时刻) 判定；缺这两列会导致跨相机/跨批次
            # 无法区分，也会让按事件范围过滤时把本事件的观察全部跳过。
            rows = [dict(row) for row in store.conn.execute(
                "SELECT o.object_ref, o.time_kind, o.payload,"
                " o.frame_id, o.observed_at, o.camera_id, o.run_id, o.kind"
                " FROM event_observations eo"
                " JOIN observations o ON o.observation_id=eo.observation_id"
                " WHERE eo.event_id=?", (event_id,))]
            # 第 70 轮：观察自带 v2 身份（capture_batch/frame_seq）时一并取出，
            # 供匹配走 exact_frame_seq；观察里没有就如实没有，由匹配显式回退。
            return [_with_observation_frame_id(row) for row in rows]
        except Exception:  # noqa: BLE001
            return []

    def _call_model_once(self, prompt, frames, frames_meta=None):
        """调用模型一次（全景）。返回原始结果供结构化解析与来源标注。

        第 53 轮：frames_meta 携带**最终请求清单**（逐帧身份/时间/类型/
        散列/父帧/区域）。provider 协议本来就有这个参数位（frames_meta
        是逐帧身份/时间/分支标签的载体），所以接口不变，但请求旁从此
        留有可核对的来源映射——不再只有"几张图"。
        """
        try:
            result = self.provider.understand_frames(
                prompt, list(frames),
                list(frames_meta) if frames_meta else None)
        except TypeError:
            # 云端 provider 接受 base64 列表；本地接受 BGR。显式区分，
            # 不做静默猜测：类型不符视为失败，不伪造描述。
            raise ValueError("provider_frame_contract_mismatch") from None
        if isinstance(result, dict) and result.get("error"):
            # 后端用 {"error": code} 表示调用失败（云端 401、编帧失败等）。
            # 原因必须带到失败记录里，否则分不清是密钥错还是网络问题。
            raise ValueError("provider_error:%s" % (result["error"],))
        return result

    #: L3 的提示词：通用，不预设场景。L2 摘要会拼在指令后面，裁图作为
    #: 附加帧一起送——**同一轮调用**，不是先调一次再补一次。
    L3_PROMPT = (
        "{instruction}画面里可能不止一处细节值得看，"
        "请一并说明这些人或物之间在做什么。"
        "看不清就说看不清，不要猜测。")

    def _effective_budget(self):
        """本轮实际预算：流水线配置（场所档案）优先，其次 worker 自己的默认。

        两处都不配时回到保守默认——绝不放开了看。
        """
        return getattr(getattr(self, "enhancement", None), "budget",
                       None) or self.l1_budget

    def _record_reselect(self, upstream, kept, report, *, stage):
        """把 L3 末端重选的淘汰记进事件账目（第 56 轮）。

        幂等：同一批上游材料 + 同一批保留结果只记一次。重试或 L3 复用
        会再次走 `_l3_runner`，若每次都累加，同一损失会被算多次。
        幂等键 = (stage, 上游身份列表, 保留身份列表) 的散列。
        """
        if not report:
            return
        dropped = report.get("dropped") or ()
        if not dropped or not report.get("n_seen"):
            # 没发生淘汰：不写空账（否则 rounds 会被无意义地撑大）
            return
        seen = getattr(self, "_reselect_seen", None)
        if seen is None:
            # 第 56 轮：幂等键必须有界。用 set() 会随"每次重选"只增不减，
            # 长期运行下变成隐式内存泄漏；LRUCounter 只保留最近 N 条，
            # 更早的重复重选最多被多记一次（可接受，且不会泄漏）。
            from .bounded_cache import LRUCounter
            seen = LRUCounter(2048)
            self._reselect_seen = seen
        # 第 58 轮：去重键必须**含事件 ID**。p57 的键只有
        # (stage, 上游身份, 保留身份, n_seen)——两个不同事件如果材料身份
        # 恰好相同（例如都用默认合成帧），就会被误判成"同一报告"而漏记。
        key = (str(getattr(self, "_l3_event_id", None) or ""),
               str(stage),
               tuple(str(getattr(r, "frame_id", None)) for r in upstream or ()),
               tuple(str(getattr(r, "frame_id", None)) for r in kept or ()),
               int(report.get("n_seen") or 0))
        # 第 57 轮：LRUCounter 是 OrderedDict，**没有 add()**——p56 这里
        # 调用了不存在的接口，会在真实末端淘汰发生时抛 AttributeError。
        # 用真实支持的接口：`in` 判存在、`[]=` 写入（自带淘汰）。
        if key in seen:
            return
        seen[key] = 1
        # 账目由调用方通过 `_l3_event_ledger` 明确传入（不读类级变量，
        # 避免多事件并发时把重选损失记到别的事件上）。
        ledger = getattr(self, "_l3_event_ledger", None)
        if ledger is None:
            # 没有明确归属就不记账，并如实计数（不静默错记到别处）
            with self._lock:
                self._stats["reselect_unattributed"] = (
                    self._stats.get("reselect_unattributed", 0) + 1)
            return
        # 走统一追加入口（递增代次，防旧快照覆盖新追加）
        event_id = getattr(self, "_l3_event_id", None)
        self._ledger_append(event_id, ledger, stage="l3_reselect",
                            report=report, kept_frames=kept)

    def _l3_runner(self, handoff, summary, extra_frames):
        """L3 层：**每个事件只调用一次模型**（全景帧 + L2 裁图一次给）。

        提示词里带 L2 的结构化摘要（对象与关系），但明确告诉模型那只是
        初判、可以否定——L2 是减负材料，不是结论。

        帧预算在这里真正生效（预算不是只写在记录里给人看的）：
        - 全景帧先按 L1 预算裁剪（**按转折保留**，见 `_select_frames`）；
          第 50 轮起不再用纯首尾截断，否则这里会把转折帧打回；
        - 有裁图时，裁图**替换**末位全景帧而不是加在后面（2026-11-14
          设计）：帧预算不增长（token 中性），换来小目标的有效分辨率。
          多帧时保留首帧锚点；单帧时同样替换，绝不增加图片数。
        """
        limit = max(1, int(getattr(self.l1_budget, "max_frames", 3) or 3))
        # 第 53 轮：末端重选必须在**记录层**做——选完还能说清每张图的来源。
        # 只对裸图重选会把身份丢掉，请求清单就退化成"几张图"。
        upstream_records = list(getattr(handoff, "frame_records", ()) or ())
        from .l1_material import FrameFact, build_request_manifest
        if upstream_records and len(upstream_records) == len(handoff.frames):
            kept_records, _reselect = UnderstandingWorker._select_frame_facts(
                upstream_records, [], limit=limit,
                stage=getattr(handoff, "stage", "onset"), keep_report=True)
            # 第 56 轮：**消费**末端重选真正发生的淘汰，不能漏账。
            # 淘汰按 `_record_reselect` 的幂等键累计：同一批材料被重复
            # 重选（重试/复用）不会把同一损失算两次。
            self._record_reselect(upstream_records, kept_records,
                                  _reselect,
                                  stage=getattr(handoff, "stage", "onset"))
            panorama_records = list(kept_records)
            panorama = [record.frame for record in panorama_records]
        else:
            # 没有记录（旧调用方）：照常按转折选帧，但身份如实未知
            panorama = self._select_frames(
                list(handoff.frames), [], limit=limit,
                facts=tuple(getattr(handoff, "object_facts", ()) or ()),
                stage=getattr(handoff, "stage", "onset"))
            panorama_records = [FrameFact(frame) for frame in panorama]
        # 裁图条目：现在 pipeline 传的是完整条目（含区域/来源），
        # 兼容旧调用方的裸图。
        crop_items = []
        for item in (extra_frames or ()):
            if isinstance(item, dict):
                crop_items.append(item)
            elif item is not None:
                crop_items.append({"image": item})
        crops = [self._fit_crop(item.get("image")) for item in crop_items]
        selected_crops = crops[:1] if panorama else []
        if selected_crops:
            frames = list(panorama[:-1]) + list(selected_crops)
            sent_records = panorama_records[:-1]
            # 裁图的**真实父帧**：crop_hook 从 handoff.frames[-1] 裁出，
            # 即上游最后一帧（可能与被替换的末位重选帧不同，如实记录）。
            parent = (upstream_records[-1] if upstream_records
                      else (panorama_records[-1] if panorama_records else None))
            first_crop = crop_items[0] if crop_items else {}
            # 第 76 轮：证据侧身份与散列一并带进请求清单。crop_items 由
            # record_crop_evidence 产出，带 evidence_id；其 evidence_sha256
            # 从库里的 evidence 行读不到（在 stage 内部），这里传 evidence_id，
            # 由 _attach_crop_evidence_digest 补齐文件散列。
            crop_specs = [{
                "image": selected_crops[0],
                "parent": parent,
                "region": (first_crop.get("region_px")
                           or first_crop.get("region_norm")),
                "evidence_id": first_crop.get("evidence_id"),
                "evidence_sha256": first_crop.get("evidence_sha256"),
            }]
        else:
            frames = list(panorama)
            sent_records = panorama_records
            crop_specs = []
        # 第 76 轮：把证据侧散列补进 crop_specs（record_crop_evidence 只带出
        # evidence_id，文件散列要按 id 去库里查）。查不到就如实留空——
        # 绝不拿请求侧散列顶替，那正是上一轮两个 sha「对不上」的来源。
        # 注意：worker 没有常驻 self.store（每次按需 EventStore(self.event_db)），
        # 这里也照同一模式开一次只读查询；失败就留空，绝不影响 L3 主路径。
        if any(s.get("evidence_id") and not s.get("evidence_sha256")
               for s in crop_specs):
            try:
                from .event_store import EventStore as _ES
                with _ES(self.event_db) as _store:
                    for _spec in crop_specs:
                        if not _spec.get("evidence_id"):
                            continue
                        if not _spec.get("evidence_sha256"):
                            _spec["evidence_sha256"] = _evidence_sha256(
                                _store, _spec["evidence_id"])
                        _meta = _evidence_meta(_store, _spec["evidence_id"])
                        if _meta:
                            _spec["evidence_pixel_sha256"] = _meta.get(
                                "pixel_sha256")
                            _spec["evidence_pixel_shape"] = _meta.get(
                                "pixel_shape")
            except Exception:  # noqa: BLE001
                pass
        # 最终请求清单：逐项对应 provider 实际收到的图片，
        # 与**上游选材清单**分开（上游选了什么 ≠ 最终发了什么）。
        request_manifest = build_request_manifest(
            sent_records, crop_specs, upstream_records=upstream_records)
        self._last_request_manifest = request_manifest
        base = self._current_prompt(handoff)
        prompt = self.L3_PROMPT.format(instruction=base)
        # 第 67 轮：L1 的覆盖缺口必须传给 L3（此前完全没有传）。
        _gap_note = _render_gaps_for_prompt(
            getattr(self, "_l3_event_ledger", None))
        if _gap_note:
            prompt += _gap_note
            self._last_gap_note = _gap_note
        l2_text = render_l2_for_prompt(summary)
        if l2_text:
            prompt += " " + l2_text
        elif summary is not None and not summary.used:
            # 降级要如实告诉模型：别让它以为"没有关系"就是"画面里没有互动"。
            prompt += " （对象关系分析这一步没跑成，请直接按画面判断。）"
        self._last_l3_cost = _estimate_call_cost(
            prompt, frames, self.model_ref,
            crops=len(selected_crops))
        self._last_l3_fingerprint = self._l3_material_fingerprint(
            handoff, summary, frames, prompt)
        result = self._call_model_once(
            prompt, frames, frames_meta=request_manifest["images"])
        text = self._extract_text(result)
        if not text:
            raise ValueError("empty_description")
        self._last_model_output = result
        # 第 70 轮：全文与事件号一起记（见 _same_event_model_text）。
        self._last_model_output_event = getattr(self, "_l3_event_id", None)
        return text

    def _l3_material_fingerprint(self, handoff, summary, frames, prompt):
        """Exact current L3 inputs, not the coarse scene/category cache key.

        version 2 起补上两类此前缺失的键（第 6 轮反例实测到的缺口）：
        - ``stage``：onset 与 close 是不同阶段的同帧材料，语义不同；
        - ``endpoint``：跨端点换供应商时不能沿用旧条目。

        **刻意不把原始 ``observed_at`` 放进指纹**：绝对时间戳每次调用都不同，
        放进去会让"同帧同样情形"永远无法复用——实测直接打挂了两条既有的
        L3 复用契约用例（不同时间、相同材料本应命中）。语义上的时间差异
        （刚变化 vs 静止已久）由 ``stage``、L2 状态与对象事实共同承载。
        若将来要按"经过时长"分层，应先标注数据支撑的阈值，不能凭空取整。

        version 升到 2 也让**旧条目自然失效**（指纹前缀变了），
        不需要额外的迁移或清理动作。
        端点取实例上的 ``endpoint_ref``（本地模型没有则为 None，保持稳定）。
        """
        import numpy as np
        frame_ids = []
        for frame in frames:
            array = np.asarray(frame)
            frame_ids.append({"shape": array.shape, "dtype": str(array.dtype),
                              "sha256": hashlib.sha256(array.tobytes()).hexdigest()})
        material = {"version": 2, "prompt": prompt, "model_ref": self.model_ref,
                    "config_version": self.config_version,
                    "endpoint": getattr(self, "endpoint_ref", None),
                    "stage": getattr(handoff, "stage", None),
                    "facts": list(handoff.object_facts),
                    "l2_status": summary.status,
                    "l2_detail": summary.detail,
                    "l2_objects": list(summary.objects),
                    "l2_relations": [r.as_dict() for r in summary.relations],
                    "l2_crop_count": summary.crop_count,
                    "l2_prompt": render_l2_for_prompt(summary),
                    "frames": frame_ids}
        return hashlib.sha256(json.dumps(material, sort_keys=True,
            ensure_ascii=False, default=str).encode("utf-8")).hexdigest()

    def _reuse_l3(self, event, handoff, summary, extra_frames):
        cache = getattr(self, "habituation", None)
        if cache is None or not handoff.frames:
            return None
        limit = max(1, int(getattr(self.l1_budget, "max_frames", 3) or 3))
        # 第 50 轮：这里也必须按转折裁剪。
        # 否则 submit 阶段选出的转折帧，会在送模型前被首尾截断打回。
        panorama = self._select_frames(
            list(handoff.frames), [], limit=limit,
            facts=tuple(getattr(handoff, "object_facts", ()) or ()),
            stage=getattr(handoff, "stage", "onset"))
        # 第 53 轮：extra_frames 可能是完整条目（dict），也可能是裸图，
        # 两种都接受，避免旧调用方因签名变化直接失败。
        _crop_images = []
        for item in (extra_frames or ()):
            if isinstance(item, dict):
                _crop_images.append(item.get("image"))
            elif item is not None:
                _crop_images.append(item)
        crops = [self._fit_crop(image) for image in _crop_images]
        selected = crops[:1] if panorama else []
        frames = list(panorama[:-1]) + selected if selected else list(panorama)
        prompt = self.L3_PROMPT.format(instruction=self._current_prompt(handoff))
        # 第 67 轮：复用路径同样要带缺口约束（否则同一事件两版判定不一致）。
        _gap_note = _render_gaps_for_prompt(
            getattr(self, "_l3_event_ledger", None))
        if _gap_note:
            prompt += _gap_note
            self._last_gap_note = _gap_note
        l2_text = render_l2_for_prompt(summary)
        if l2_text:
            prompt += " " + l2_text
        elif not summary.used:
            prompt += " （对象关系分析这一步没跑成，请直接按画面判断。）"
        fingerprint = self._l3_material_fingerprint(handoff, summary, frames, prompt)
        from .p4_habituation import (motion_grid_signature, pattern_key,
                                     scene_baseline_hash, layer_pattern_key)
        classes = tuple(str(f).split("×")[0] for f in handoff.object_facts
                        if isinstance(f, str))
        base_key = pattern_key(camera_id=event["camera_id"],
            baseline_hash=scene_baseline_hash(handoff.frames[-1]),
            grid_signature=motion_grid_signature([]), classes=classes,
            model_ref=self.model_ref)
        hit = cache.get(layer_pattern_key(base_key, fingerprint))
        if not hit or not hit.get("source_event_id") or not hit.get("confirmed_at"):
            return None
        from .experience import can_reuse, fact_signature
        if not can_reuse(hit, signature=fact_signature(None, handoff.object_facts)):
            return None
        self._last_l3_fingerprint = fingerprint
        self._last_l3_reuse = {"source": "reused_pattern",
            "source_event_id": hit["source_event_id"],
            "confirmed_at": hit["confirmed_at"],
            "material_fingerprint": fingerprint, "model_calls": 0}
        self._last_l3_cost = {"images": 0, "crops": 0,
                              "text_tokens_est": 0, "image_tokens_est": 0,
                              "token_basis": "no_model_call"}
        with self._lock:
            self._stats["habituation_hits"] = self._stats.get("habituation_hits", 0) + 1
        return {"text": hit["text"], **self._last_l3_reuse}

    def _current_prompt(self, handoff=None):
        """本轮提示词（策略层/结构化/对象事实已在 _understand 里组装好）。"""
        return getattr(self, "_prompt_for_run", None) or self.prompt

    def _run_layers(self, store, event, event_id, item, handoff, prompt):
        """跑 L2 → L3 → L4；返回 (l4_result, l2_summary, l3_text, model_output)。

        任何一层的异常都只降级：L2 失败 → L3 直接看全景；L3 失败 → 退回
        单次全景调用；L4 失败 → 不出最终记录，但理解结果照常落库。
        """
        self._prompt_for_run = prompt
        self._last_model_output = None
        self._last_model_output_event = None
        pipeline = self.enhancement
        if handoff is None or not handoff.ready():
            # L1 没成立（无关键帧/身份不全）：不进慢系统，交给调用方走
            # 单次全景调用。
            return None, None, None, None
        # 预算以流水线配置为准（场所档案给的是全局值）；流水线没配就用
        # worker 自己的默认值——两处都不配时回到保守默认，绝不放开了看。
        budget = self._effective_budget()
        self.l1_budget = budget
        # 第 54 轮：L2 的框也必须来自**那一次统一匹配**，不能用事件内
        # 全部观察混合取框（那会让 L2 与 L3 看到不同的对象集合）。
        from .l1_material import match_source_frame as _match_frame
        _l1_records = list(getattr(handoff, "frame_records", ()) or ())
        _object_obs = [o for o in (handoff.observations or ())
                       if isinstance(o, dict) and o.get("kind") == "object"]
        # 第 59 轮：交接保留的是**材料预算**（帧可能多于最终发送的），
        # 所以不能盲取"最后一条记录"当源帧——它的时刻可能根本没有对象观察。
        # 改为：在材料记录里按**新到旧**逐个用统一匹配试，取第一个真正
        # 匹配上的那一帧（对象观察只属于一个采样时刻，因此唯一）。
        # 仍然只认 `match_source_frame` 的结论，不引入第二套判定。
        _l2_match = None
        _l2_frame = None
        for _record in reversed(_l1_records):
            _candidate_at = getattr(_record, "observed_at", None)
            # 第 70 轮：v2 身份优先（相机+采集批次+批次内序号），时间仅回退。
            _try = _match_frame(_object_obs,
                                camera_id=handoff.camera_id,
                                run_id=handoff.run_id,
                                observed_at=_candidate_at,
                                capture_batch=getattr(
                                    _record, "capture_batch", None),
                                frame_seq=getattr(_record, "frame_seq", None))
            if _try["status"] == "matched":
                _l2_match = _try
                _l2_frame = getattr(_record, "frame", None)
                break
        if _l2_match is not None and _l2_frame is None:
            # 记录里没有图（旧调用方）：退回 handoff 的末帧，位置如实
            _l2_frame = handoff.frames[-1] if handoff.frames else None
        if _l2_match is not None:
            boxes, labels, confidences = _boxes_from_observations(
                _l2_match["observations"], _l2_frame)
        else:
            # 没有唯一对应：如实为空（L2 会记 skipped_no_boxes），不借用别帧
            boxes, labels, confidences = [], [], []
        # 第 78 轮（条线 C）：框还可以来自**这一帧自己记录下来的框**。
        # 为什么需要：兜底帧（增量路径追加的最近有框帧）的观察往往不在本事件
        # 已关联观察里，Observation 匹配为空 → L2 只看到 0 个框，版本被
        # skipped_insufficient_input 挡住（p77 终盘就是 1 个框）。
        # 而这一帧的像素框已经在源帧记录里（box_source=boxed_tail_pixels /
        # source_frame），本来就是真实检测换算出来的，不需要再向观察要一遍。
        # 纪律：只在**观察侧取不到框**时才用记录里的框，并如实标出框来源；
        # 观察能取到时不动（观察是更新的事实）。
        if not boxes and _l2_match is not None:
            for _rec in reversed(_l1_records):
                _rec_boxes = tuple(getattr(_rec, "boxes_px", ()) or ())
                if not _rec_boxes:
                    continue
                if getattr(_rec, "observed_at", None) is not None:
                    _target_ms = (_l2_match.get("target_ms")
                                  if isinstance(_l2_match, dict) else None)
                    if _target_ms is not None:
                        try:
                            _rec_ms = int(round(float(
                                _rec.observed_at) * 1000.0))
                        except (TypeError, ValueError):
                            _rec_ms = None
                        if _rec_ms != int(_target_ms):
                            continue
                boxes = list(_rec_boxes)
                labels = list(getattr(_rec, "labels", ()) or ())
                confidences = list(getattr(_rec, "confidences", ()) or ())
                _box_origin = (getattr(_rec, "box_source", None)
                               or "source_frame_record")
                break
            else:
                _box_origin = "observations"
        else:
            _box_origin = "observations" if boxes else "none"
        # 第 78 轮：只有在**观察与同帧记录都取不到**时，才退到「本批任意源帧
        # 记录里框最多的那一帧」。为什么允许：兜底帧被附加到末位时，它的
        # 采样时刻与当前帧不同，`target_ms` 定位必然落空（p78 tag1/tag3 的
        # v3 就是这样只拿到 1 个框）。这一帧的框是真实检测换算的，属于同一批
        # 材料；借用必须**显式标注**来源与帧号，且只在本批记录内选，不跨事件。
        # 第 79 轮：门槛从「一个框都没有」放宽到「不足 2 框」。
        # 为什么：观察侧只给 1 个框时，L2 会判 fewer_than_two_boxes:1 而根本
        # 不跑；但同一批材料里可能有另一帧带着 ≥2 框（例如兜底帧 / 本批里
        # 对象更全的那帧）。只有把这种情形也纳入回退，「必须靠本批回退才够
        # 2 框」才可能在生产库上出现，而不是永远走不到。
        # 第 80 轮：回退前的观察框数要留痕（用于解释「为什么需要回退」）。
        _obs_box_count = len(boxes)
        if len(boxes) < 2:
            _best = None
            for _rec in _l1_records:
                _rb = tuple(getattr(_rec, "boxes_px", ()) or ())
                if len(_rb) < 2 or len(_rb) <= len(boxes):
                    continue
                if _best is None or len(_rb) > len(_best[0]):
                    _best = (_rb, _rec)
            if _best is not None:
                boxes = list(_best[0])
                labels = list(getattr(_best[1], "labels", ()) or ())
                confidences = list(getattr(_best[1], "confidences", ())
                                   or ())
                # 第 79 轮：来源里带上这一帧自己的标记，读库能区分
                # 「兜底帧 / 增量 / 观测」三种路径。
                _box_origin = "batched_source_frame:%s%s" % (
                    getattr(_best[1], "frame_seq", "?"),
                    ("+" + str(getattr(_best[1], "boxed_source")))
                    if getattr(_best[1], "boxed_source", None) else "",)
                _box_origin_seq = getattr(_best[1], "frame_seq", None)
                _box_origin_boxed = getattr(_best[1], "boxed_source", None)
                # 第 80 轮：回退**真的被用到**必须计数并可归因。
                # 为什么：p79 明确了「门槛放宽」本身不是关闭条件，要有终盘
                # 库里的样例。没有计数就只能靠每次翻库去数，容易漏。
                # 注意：计数器挂在 **worker** 上（不是 convergence runtime 的
                # _learning_counters —— 那是另一个类，这里没有）。
                try:
                    _cnt = self._l2_box_fallback_counters
                except AttributeError:
                    _cnt = None
                if _cnt is not None:
                    _cnt["l2_box_fallback"] = (
                        _cnt.get("l2_box_fallback", 0) + 1)
                    _cnt["l2_box_fallback_obs_boxes"] = (
                        _cnt.get("l2_box_fallback_obs_boxes", 0)
                        + max(0, _obs_box_count))
            else:
                _box_origin_seq = None
                _box_origin_boxed = None
        else:
            _box_origin_seq = None
            _box_origin_boxed = None
        # 第 80 轮关键修正：**L2 实际读的是 handoff.boxes_px**（p3_pipeline 的
        # _run_l2 用 handoff.labels / handoff.boxes_px），不是 context 里的
        # l1_boxes_px。此前只改 context，于是回退选中的帧框数没进 L2，
        # 库里出现 scope.box_origin=batched_source_frame:35+incremental 但
        # n_boxes=1、仍 skipped_insufficient_input 的自相矛盾样例。
        # 这里把回退结果同步到 handoff，L2 才真的用上。
        if len(boxes) != _obs_box_count:
            try:
                handoff.boxes_px = tuple(boxes or ())
                handoff.labels = tuple(labels or ())
                handoff.confidences = tuple(confidences or ())
            except AttributeError:
                pass
        context = {
            "event_id": event_id,
            "event": dict(event) if event is not None else {},
            "observations": list(handoff.observations),
            "frames": list(handoff.frames),
            "object_facts": list(handoff.object_facts),
            "stage": item.get("stage", "onset"),
            "store": store,
            # L1 对象框必须进 context：L2 关系推理与拆图都依赖它。
            "l1_boxes_px": boxes,
            "l1_labels": labels,
            "l1_confidences": confidences,
            # 第 78 轮：框到底是从观察取的还是从源帧记录取的，必须可读。
            "l1_box_origin": _box_origin,
            # 第 79 轮：回退时用到的源帧序号与它的 boxed_source，便于区分路径。
            "l1_box_origin_seq": _box_origin_seq,
            "l1_box_origin_boxed_source": _box_origin_boxed,
            "camera_id": handoff.camera_id,
            "model_ref": self.model_ref,
            "crop_hook": getattr(self, "crop_hook", None),
            "config_version": self.config_version,
            "evidence_refs": tuple(handoff.evidence_refs),
            "recording_refs": self._recording_refs_of(store, event_id),
            "l1": handoff,
            "l3_reuse": lambda h, s, f: self._reuse_l3(event, h, s, f),
        }
        # L3 由本 worker 调（pipeline 不认识模型）：把单次调用能力注入进去，
        # 让 L2 摘要、裁图与全景在同一次调用里一起送。
        if getattr(pipeline, "l3_runner", None) is None:
            pipeline.l3_runner = self._l3_runner
        try:
            result, attempts = pipeline.run(context)
        except Exception as exc:  # noqa: BLE001
            # 流水线自身出问题也不能吞掉理解：退回单次全景调用。
            with self._lock:
                self._stats["last_error"] = "layers:" + type(exc).__name__
            return None, None, None, None
        with self._lock:
            if attempts:
                self._stats["enhanced"] = (
                    self._stats.get("enhanced", 0) + len(attempts))
            for attempt in attempts or ():
                if attempt.ok is False and attempt.step in ("crop", "l3"):
                    self._stats["last_error"] = "%s:%s" % (attempt.step,
                                                           attempt.detail)
        summary = context.get("l2_summary")
        l3_text = context.get("l3_text")
        model_output = self._last_model_output
        # 分层耗时（l1/l2/crop/l3/l4）随事件记录落库：成本可核对。
        self._last_layer_timings = {
            attempt.step: attempt.elapsed_ms
            for attempt in attempts or () if attempt.finished_at is not None}
        if l3_text and model_output is None and self._last_l3_reuse is None:
            # L3 由 pipeline 调用过：结构化解析仍要基于模型原文。这里没有
            # 原文（runner 只回文本），就用 L3 文本本身（它确实来自模型）。
            model_output = {"text": l3_text}
        return result, summary, l3_text, model_output

    @staticmethod
    def _recording_refs_of(store, event_id):
        """事件已登记的录像区间（只引用，不复制文件）。"""
        try:
            return tuple(row["ref_id"] for row in store.recording_refs_of(
                event_id))
        except Exception:  # noqa: BLE001
            return ()

    def _layer_payload(self, handoff, summary):
        """分层记录：哪几层参与、L2 是否被跳过（降级必须留痕）。

        成本字段（2026-11-14 起）：本轮 L3 调用的图数与 token 估算
        （`layers.l3`），以及各层耗时（`layers.timings_ms`）——
        "L2 是否真减负"从此可以用事件库里的数据回答，不用进程内探针。
        """
        payload = {"l1": (handoff.as_dict() if handoff is not None else None),
                   "l2": (summary.as_dict() if summary is not None else None),
                   "l3_calls": 0 if self._last_l3_reuse else 1}
        # 第 67 轮：缺口是否**真的传给了模型**必须可核对——
        # 只写在 prompt 里、事后无从查证，等于无法证明缺口传达发生过。
        _gap_note = getattr(self, "_last_gap_note", None)
        if _gap_note:
            payload["l3_gap_note"] = str(_gap_note)
        # 第 64 轮：材料保留的实际状态也要能在描述里查到。
        # 只停在运行时对象上（_retention_degraded）等于界面上看不见。
        _retention_degraded = getattr(self, "retention_degraded", None)
        if _retention_degraded:
            payload["material_retention_degraded"] = str(_retention_degraded)
        cost = getattr(self, "_last_l3_cost", None)
        if isinstance(cost, dict):
            payload["l3"] = dict(cost)
        timings = getattr(self, "_last_layer_timings", None)
        if timings:
            payload["timings_ms"] = dict(timings)
        if summary is not None and not summary.used:
            payload["l2_skipped"] = True
            payload["l2_skip_reason"] = summary.status
        elif summary is None:
            # 整条慢链没跑（没有关键帧/没有增强链）：同样要写清楚。
            payload["l2_skipped"] = True
            payload["l2_skip_reason"] = "layers_not_run"
        return payload


    #: 关注等级 → 推送文案前缀。只有 notice/urgent 才打扰人。
    _ATTENTION_WORDS = {"notice": "提示", "urgent": "紧急"}

    def _notify_attention(self, store, event, event_id, description_id,
                          text, attention):
        """模型（经确定性兜底后）判断需要关注 → 推送一条“建议关注”。

        这正是“不用守着屏幕”的核心：人只在值得看的时候被叫。它是建议，
        不是告警——文案明确“未核实”，告警仍由管理员规则决定。
        同一事件同一等级只推一次；等级上升（提示→紧急）再推一次。
        """
        if not isinstance(attention, dict) or not attention.get("attend"):
            return False
        level = attention.get("level")
        word = self._ATTENTION_WORDS.get(level)
        if word is None:
            return False
        try:
            camera_id = event["camera_id"]
        except (IndexError, KeyError, TypeError):
            camera_id = None
        quiet = False
        quiet_for = getattr(self, "attention_quiet", None)
        if callable(quiet_for):
            try:
                quiet = bool(quiet_for(camera_id))
            except Exception:  # noqa: BLE001
                quiet = False
        category = attention.get("category") or ""
        payload = {"source": "understanding", "attention": attention,
                   "description_id": description_id}
        if self._publish_gated():
            # 未通过收益裁决：同样不作为正式告警外推（集中判定）。
            payload.update({"quiet": True,
                            "quiet_reason": "publish_gated",
                            "publish_gated": True})
        elif quiet:
            payload.update({"quiet": True, "quiet_reason": "rules_only"})
        try:
            return store.add_notification(
                "attention:%s:%s" % (event_id, level), event_id,
                "semantic_update",
                "模型建议关注（%s%s）：%s（未核实，请查看证据）" % (
                    word, ("·" + category) if category else "",
                    str(text)[:120]),
                dedupe_key="attention:%s" % (level,),
                t_event=event["t_start"], created_at=time.time(),
                payload=payload)
        except Exception:  # noqa: BLE001
            with self._lock:
                self._stats["attention_notify_error"] = (
                    self._stats.get("attention_notify_error", 0) + 1)
            return False

    def _publish_description(self, event_id, version):
        """新描述 → 总线通知；异常不影响写入。"""
        bus = getattr(self, "bus", None)
        if bus is None:
            return
        try:
            bus.publish("description_added", event_id=event_id,
                        version=version)
        except Exception:  # noqa: BLE001
            pass

    def _publish_gated(self):
        """L4 是否被收益裁决挡在正式发布之外。

        装配与发布分离（第 20 轮）：链路照跑、描述照落库，
        但没通过证据裁决的结果不得作为正式告警推给外部出口。
        这里集中判定，所有正式通知都走它，避免只在某处拦截。
        """
        pipeline = getattr(self, "enhancement", None)
        return bool(getattr(pipeline, "publish_gated", False))

    def _publish_l4(self, store, event, event_id, result, summary):
        """把 L4 的**完整内容**推出去：落一版最终描述 + 一条通知（SSE/出口）。

        旧实现只推"事件开始了"这类事实，整理后的内容留在库里没人看；
        推送载体也不新造：最终记录成为一版描述（工作台可见），同时经
        notifications 走既有出口（convergence_notify / SSE 总线）。

        证据与录像只写引用（event_evidence、recording_refs），不复制图片。
        """
        text = result.text
        # 第 69 轮：L4 终版同样要过缺口拦截。它是**工作台默认展示**的那一版，
        # 漏拦等于把越界结论直接摆到人眼前。
        _gap_note_l4 = getattr(self, "_last_gap_note", None)
        # 第 70 轮：result.text 由 scam/p3_fusion_runner.render_version() 拼接
        # L4 条目文本而来，**不是** L3 模型原文。结构化核查（p70 保证用例）：
        #   - L3 分支文本按 observation/inference 条目**逐字**进正文，
        #     所以「依据」段不丢；
        #   - 被丢掉的是 gap/conflict 条目（模型未确认、缺因子说明），
        #     它们不进正文——因此渲染文本不能当“模型全文”用。
        # 第 71 轮：判定文本三档，**绝不拿渲染文本判**——
        #   1) 本事件留存的模型全文 → model_full_text；
        #   2) 否则 result.layers['l3']['text']（L3 文本，含「依据」段）
        #      → l3_text（它来自模型或已确认的复用条目，不是我们自己拼的视图）；
        #   3) 两者都没有 → 不判定：gap_guard_basis=no_model_text、
        #      judged=False、gap_blocked_terms=[]，并在开放项里登记
        #      “该次 L4 没有同级判定”。
        _model_text_l4 = self._same_event_model_text(event_id)
        if _model_text_l4:
            _guard_source_l4 = GAP_BASIS_MODEL_FULL
        else:
            _l3_layer = (result.layers.get("l3")
                         if isinstance(result.layers, dict) else None)
            _model_text_l4 = (
                _l3_layer.get("text") if isinstance(_l3_layer, dict) else "")
            if not isinstance(_model_text_l4, str):
                _model_text_l4 = ""
            _guard_source_l4 = (GAP_BASIS_L3_TEXT if _model_text_l4.strip()
                                else GAP_BASIS_NO_MODEL_TEXT)
        _l4_judged = bool(_model_text_l4.strip())
        _guard_basis_l4 = _gap_guard_basis(
            _model_text_l4, text, source=_guard_source_l4,
            gap_note=_gap_note_l4)
        if _l4_judged:
            text, _blocked_l4 = _guard_under_gap(
                text, _gap_note_l4, model_text=_model_text_l4)
        else:
            # 第 71 轮：没有同级文本就**不判**。
            # 这里绝不能退化成“用渲染文本判”——即便 _guard_under_gap 有
            # stored_text 回落，那也是把 render_version 丢弃 gap/conflict 的
            # 视图当成判定依据。宁可这一版没有判定，也不伪造同级保证。
            _blocked_l4 = []
        # 第 76 轮：版本号不在事务外先算（并发写者会算出同一个号后撞
        # (event, version) 唯一键被静默去重）；交给 _append_description_version，
        # 它把「取 MAX(version)+1」与插入放进同一个写事务。
        # 最终记录同样带上本轮成本字段：单看这版记录就能核对这次事件
        # 花了多少图与 token（估算口径见 _estimate_call_cost）。
        layers = dict(result.layers or {})
        if isinstance(getattr(self, "_last_l3_cost", None), dict):
            layers.setdefault("l3", dict(self._last_l3_cost))
        if getattr(self, "_last_layer_timings", None):
            layers.setdefault("timings_ms", dict(self._last_layer_timings))
        l1 = result.layers.get("l1") if isinstance(result.layers, dict) else None
        frame_count = l1.get("frames") if isinstance(l1, dict) else None
        # 最终记录由本地 L2/L4 整理产出，不是云端重新理解：记成云端会让
        # 成本核算与质量评估双重失真。
        _l4_payload = {"kind": self.classify_text(text),
                       "stage": "final",
                       "gap_blocked_terms": list(_blocked_l4),
                       # 第 70 轮：L4 判定依据（全文 / L3 文本 / 没判）。
                       # 第 71 轮：judged 明确写出这次到底判没判——
                       # no_model_text 时 judged=False，不许被读成“判过没命中”。
                       **_guard_basis_l4,
                       "judged": _l4_judged,
                       "layer": "l4",
                       "frame_count": frame_count,
                       "summary": result.summary,
                       "fusion_status": result.status,
                       "fusion_version_id": result.version_id,
                       "evidence_refs": list(result.evidence_refs),
                       "recording_refs": list(result.recording_refs),
                       "l3_reuse": self._last_l3_reuse,
                       "l3_material_fingerprint": self._last_l3_fingerprint,
                       "layers": layers,
                       # 评估模式下产出的整理结果仅供测量，不得被当成生产结论。
                       "evaluation_only": bool(result.evaluation_only),
                       # 第 27 轮：门控状态必须**随描述一起落库**。
                       # 工作台读的是这份数据（_analysis_of），只写在通知
                       # payload 里的话，详情页永远显示“已发布”。
                       "publish_gated": self._publish_gated()}

        def _build(write_version):
            return {"description_id": "desc:%s:v%d" % (event_id,
                                                       write_version),
                    "source": ("pattern" if self._last_l3_reuse else "vlm"),
                    "text": text,
                    "evidence_refs": result.evidence_refs,
                    "model_ref": "local-fusion",
                    "fingerprint": self._fingerprint(text),
                    "payload": _l4_payload}

        version = self._append_description_version(store, event_id, _build)
        if version is None:
            raise DescriptionVersionConflict(
                "event %s: L4 描述版本回调没有产出写入内容" % (event_id,))
        self._publish_description(event_id, version)
        with self._lock:
            self._stats["l4_published"] = self._stats.get("l4_published", 0) + 1
        quiet = self._camera_is_quiet(event)
        payload = {"source": "l4", "layer": "l4",
                   "description_id": "desc:%s:v%d" % (event_id, version),
                   "fusion_version_id": result.version_id,
                   "fusion_status": result.status,
                   "summary": result.summary,
                   "evidence_refs": list(result.evidence_refs),
                   "recording_refs": list(result.recording_refs),
                   "layers": layers,
                   "evaluation_only": bool(result.evaluation_only)}
        if self._publish_gated():
            # 未通过收益裁决：结构照记，但不作为正式告警外推。
            payload.update({"quiet": True,
                            "quiet_reason": "publish_gated",
                            "publish_gated": True})
        elif quiet:
            payload.update({"quiet": True, "quiet_reason": "rules_only"})
        try:
            store.add_notification(
                "l4:%s" % (event_id,), event_id, "semantic_update", text,
                dedupe_key="l4", t_event=event["t_start"],
                created_at=time.time(), payload=payload)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._stats["l4_notify_error"] = (
                    self._stats.get("l4_notify_error", 0) + 1)
                self._stats["last_error"] = "l4_notify:" + type(exc).__name__
        # 总线：让工作台立刻看到最终记录，而不只是"有新描述"这种事实。
        bus = getattr(self, "bus", None)
        if bus is not None:
            try:
                # 复用统一序列化：SSE 与 MQTT/webhook 同一套字段，避免漂移。
                from .convergence_notify import build_l4_content
                content = build_l4_content(
                    summary=result.summary,
                    fusion_status=result.status,
                    fusion_version_id=result.version_id,
                    evidence_refs=result.evidence_refs,
                    recording_refs=result.recording_refs,
                    layers=layers,
                    evaluation_only=bool(result.evaluation_only),
                    text=text,
                    # 第 26 轮：门控状态随推送一起发出，前端据此
                    # 标“尚未正式发布”，不得画成已发布告警。
                    publish_gated=self._publish_gated())
                bus.publish("l4_ready", event_id=event_id,
                            version=version, **content)
            except Exception:  # noqa: BLE001
                pass

    def _camera_is_quiet(self, event):
        """该相机是否处于"只进工作台、不打扰人"的推送分级。"""
        quiet_for = getattr(self, "attention_quiet", None)
        if not callable(quiet_for):
            return False
        try:
            camera_id = event["camera_id"]
        except (IndexError, KeyError, TypeError):
            camera_id = None
        if camera_id is None:
            return False
        try:
            return bool(quiet_for(camera_id))
        except Exception:  # noqa: BLE001
            return False

    def _fit_crop(self, image):
        """长边超过上限时在内存里缩小；失败就原样返回。

        L3 与全景帧在**同一次**调用里送出，所以裁图必须先缩到预算边长：
        否则裁图会把这次调用的像素预算顶爆（少看图才是低消耗的落点）。
        """
        limit = int(getattr(self.l1_budget, "crop_max_side", 0) or 0)
        try:
            height, width = image.shape[:2]
        except (AttributeError, ValueError):
            return image
        if limit <= 0 or max(height, width) <= limit:
            return image
        try:
            import cv2
            scale = float(limit) / max(height, width)
            return cv2.resize(image, (max(1, int(width * scale)),
                                      max(1, int(height * scale))),
                              interpolation=cv2.INTER_AREA)
        except Exception:  # noqa: BLE001
            return image

    def _record_attempt(self, event_id, outcome, detail=None):
        """尽力记录尝试结局；记录失败绝不影响事件与证据。

        优先复用外部注入的 `store`：停机阶段另开连接容易与主库冲突，
        导致记录写不进去（实测 abandoned 一直没落库）。
        """
        shared = getattr(self, "store", None)
        if shared is not None:
            try:
                shared.record_understanding_attempt(
                    "att:%s:%s" % (event_id, outcome), event_id, outcome,
                    detail=detail, model_ref=self.model_ref)
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            store = EventStore(self.event_db)
            try:
                store.record_understanding_attempt(
                    "att:%s:%s" % (event_id, outcome), event_id, outcome,
                    detail=detail, model_ref=self.model_ref)
            finally:
                store.close()
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    @staticmethod
    def _build_frame_facts(frames, *, limit=3, facts=(), motions=None,
                           stage="onset", event_id=None, observed_at=None,
                           camera_id=None, run_id=None, source_frames=None):
        """裸帧 → 逐帧记录 → 按转折选材；返回 (记录列表, 本轮账目)。

        单帧时任务级事实就是它的；多帧时不把同一份事实套给每一帧
        （那是任务明令禁止的做法），交由 l1_material 如实标未知。

        第 53 轮：**报告随返回值一起传出**，不再写类级单例。
        类级中转有三个问题：多事件并发互相覆盖、调用方无法判定账目
        属于谁、以及"重选后旧账目被覆盖"会让损失凭空消失。
        """
        from .l1_material import frames_to_facts

        records = frames_to_facts(
            frames, camera_id=camera_id, run_id=run_id,
            event_id=event_id, observed_at=observed_at,
            facts=facts, motions=motions,
            source_frames=source_frames)
        if not records:
            return [], None
        kept, report = UnderstandingWorker._select_frame_facts(
            records, [], limit=limit, stage=stage, keep_report=True)
        return kept, report

    def _select_frame_facts(existing, incoming, limit=3, stage="onset",
                            keep_report=False):
        """按**转折**合并逐帧记录（第 51 轮），全程保留身份不拆。

        与 p50 的区别（p50 的做法已被本轮任务列为禁止）：
          - 不再用 "f0/f1" 之类临时序号冒充图片身份，也不再拿 float(index)
            当采样时间——直接沿用传入 FrameFact 自己的身份；
          - 不再返回裸图片，避免身份、事实、保留原因在返回处丢失；
          - 不再给所有帧套同一份任务级 facts。

        入参可以是 FrameFact 列表，也可以是裸 ndarray（后者会被包成
        缺身份的记录，如实标未知，不伪造 frame_id）。
        """
        from .l1_material import FrameFact, KeyframeSelector

        def _coerce(item):
            if isinstance(item, FrameFact):
                return item
            if item is None:
                return None
            # 裸帧：身份未知，如实置空，不编造
            return FrameFact(item)

        merged = []
        for group in (existing, incoming):
            for item in (group or ()):
                coerced = _coerce(item)
                if coerced is not None:
                    merged.append(coerced)
        if not merged:
            return ([], {}) if keep_report else []
        if len(merged) <= limit:
            report = {"budget": limit, "n_seen": len(merged),
                      "n_kept": len(merged), "kept": [f.as_record()
                                                      for f in merged],
                      "dropped": [], "complete": True}
            return (merged, report) if keep_report else merged
        selector = KeyframeSelector(budget=limit)
        for index, item in enumerate(merged):
            selector.offer(item,
                           is_end=(index == len(merged) - 1
                                   and stage == "close"))
        kept = selector.selected()
        if not kept:
            # 极端兜底：仍保留首尾，但仍是记录（不退回裸图）
            fallback = ([merged[0]] + merged[-(limit - 1):]
                        if limit > 1 else [merged[-1]])
            report = {"budget": limit, "n_seen": len(merged),
                      "n_kept": len(fallback),
                      "kept": [f.as_record() for f in fallback],
                      "dropped": [{"reason": "selector_returned_empty"}],
                      "complete": False}
            return (fallback, report) if keep_report else fallback
        # 第 77 轮（条线 C）：**兜底帧必须活到落库**。
        # 为什么：兜底帧被追加到源帧末位（box_source=boxed_tail_pixels），它既
        # 不是结束帧也不是转折帧，选帧器只当它是 latest —— 预算满时会被淘汰。
        # 实测后果：p77 前两次 A/B 里 boxed_tail_attached=3、
        # boxed_tail_pixel_boxes=6，但落库版本里一条 boxed_source=incremental
        # 都没有，L2 自然用不上兜底帧的框。
        # 这里只做一件事：选完再核一遍，兜底帧被丢了就换回来，并如实记账。
        report = None
        _boxed_kept = [f for f in kept
                       if getattr(f, "box_source", None)
                       == "boxed_tail_pixels"]
        _boxed_all = [f for f in merged
                      if getattr(f, "box_source", None)
                      == "boxed_tail_pixels"]
        if _boxed_all and not _boxed_kept:
            _drop_index = None
            for _index in range(len(kept) - 1, -1, -1):
                if getattr(kept[_index], "box_source", None) != (
                        "boxed_tail_pixels"):
                    _drop_index = _index
                    break
            if _drop_index is not None:
                _evicted = kept[_drop_index]
                kept[_drop_index] = _boxed_all[-1]
                if report is None:
                    report = {}
                report.setdefault("dropped", []).append(
                    {"frame": _evicted.as_record(),
                     "reason": "made_room_for_boxed_tail",
                     "replaced_by": _boxed_all[-1].as_record()})
                report["boxed_tail_forced"] = True
        if report is None:
            report = selector.report()
        return (kept, report) if keep_report else kept

    @staticmethod
    def _select_frames(existing, incoming, limit=3, facts=(),
                      motions=None, stage="onset"):
        """兼容入口：返回裸帧列表（旧签名）。

        新代码应使用 _select_frame_facts 以保留身份与账目；
        这里只供尚未迁移的调用点使用，内部同样按转折选帧。
        """
        # 兼容入口：把裸帧 + motions 组装成记录后再选，
        # 否则 motions 会被忽略、转折判断退化成首尾截断。
        from .l1_material import frames_to_facts
        merged_raw = []
        for group in (existing, incoming):
            for frame in (group or ()):
                if frame is not None:
                    merged_raw.append(frame)
        motion_list = list(motions or ())
        records = frames_to_facts(
            merged_raw, facts=tuple(facts or ()), motions=motion_list)
        kept = UnderstandingWorker._select_frame_facts(
            records, [], limit=limit, stage=stage)
        return [item.frame for item in kept]

    @staticmethod
    def _merge_frames(existing, incoming, limit=3):
        """合并多帧：保留最早一帧、最新一帧，总数不超过 limit。

        前/中/后三帧的语义由调用方决定顺序；这里只保证不丢首尾、不超量。
        """
        frames = []
        for group in (existing, incoming):
            for frame in (group or ()):
                if frame is not None:
                    frames.append(frame)
        if len(frames) <= limit:
            return frames
        if limit <= 1:
            # 只留一帧时必须留**最新**那张（当前/结束状态），
            # 留成"变化前"会描述一张已经过时的画面。
            return [frames[-1]]
        # 保留首帧与尾部若干帧：首帧是变化前，尾帧是最新状态。
        return [frames[0]] + frames[-(limit - 1):]

    #: 分层关键词：只做**保守**归类，不假装能判断语义真伪。
    _INFERENCE_MARKERS = ("可能", "似乎", "应该是", "大概是", "推测",
                          "或许", "也许", "估计")
    _UNKNOWN_MARKERS = ("不确定", "无法判断", "细节不足", "看不清",
                        "无法确定", "不清楚")

    #: 结构化输出的字段标签。契约要求模型按行写：描述/对象/关系/关注/
    #: 等级/类别/依据/不确定。**标签本身不是语义**，取值才是。
    #: 早期实现直接对全文本做子串匹配，于是「不确定：无」（标签+否定值）
    #: 与「关注：不确定」（别的字段的取值）都触发了 unknown 词表。
    _UNCERTAINTY_FIELD = re.compile(u"不确定[:：][ \t]*([^|\n]*)")
    _DESCRIPTION_FIELD = re.compile(u"描述[:：][ \t]*([^|\n]*)")
    #: 字段取值末尾的标点：模型常写「无。」「没有。」，标点不该改变语义。
    _TRAILING_PUNCT = u"。．.！!，,；;、:： \t\r\n"
    #: 「描述」字段标签前面允许出现的东西（L4 会在前面加「（材料不全）」一类前缀）。
    #: 只认**明确的分隔**，正文里顺嘴提到的「这不是描述：」不算字段。
    #: 分隔有两类：
    #:   1) 纯标点/空白（`- `、`【】` 之类）；
    #:   2) 一整个方括号注释（`（材料不全）`）——括号里可以有任意文字，
    #:      但它必须是**整段被括号包住**，后面的正文才算描述。
    _LABEL_LEAD = u"（）()【】[]「」『』）)】］｝｣-*·•—–\u3000 \t"
    _LABEL_ANNOTATION = re.compile(
        u"^[（(【\\[「『｢][^（()）【】\\[\\]」』｣]*[）)】\\]」』｣]$")
    #: 明确表达「没有不确定」的**整值**（剥掉尾部标点后全等才算）。
    #: 用全等而非前缀：「没有看清」「暂无法判断」都以否定词开头，
    #: 但它们是**真的看不清**，前缀匹配会把它们读反（本轮实测 4/7 误判）。
    _NEGATED_VALUES = frozenset([
        u"", u"无", u"没有", u"暂无",
        u"无不确定", u"没有不确定", u"暂无不确定",
        u"无异常", u"没有异常", u"无异常情况",
    ])

    @classmethod
    def _uncertainty_field(cls, text):
        """取结构化输出里「不确定：」字段的**值**（没有该字段返回 None）。

        区分三种情况，不能混为一谈：
          None         —— 没有该字段（自由文本/旧格式），沿用原词表判定；
          空/无/没有  —— 模型明确表示**没有**不确定（这是肯定，不是含糊）；
          其它文本     —— 模型确实表达了不确定。
        """
        if not isinstance(text, str):
            return None
        match = cls._UNCERTAINTY_FIELD.search(text)
        if match is None:
            return None
        return match.group(1).strip()

    @classmethod
    def _description_field(cls, text):
        """取结构化输出里「描述：」字段的**值**（自由文本返回 None）。

        第 68 轮：允许标签前面有**明确分隔**（`（材料不全）描述：…`、`- 描述：…`），
        否则 L4 融合版这类带前缀的正文永远抽不到描述，分级只能退回自由文本。
        但正文里顺嘴提到的（`他说这不是描述：`）**不算**字段——那是行文不是标签。
        """
        if not isinstance(text, str):
            return None
        for line in text.splitlines():
            stripped = line.strip()
            for match in cls._DESCRIPTION_FIELD.finditer(stripped):
                head = stripped[:match.start()]
                if not head:
                    return match.group(1).strip()
                if all(ch in cls._LABEL_LEAD for ch in head):
                    return match.group(1).strip()
                if cls._LABEL_ANNOTATION.match(head.strip()):
                    return match.group(1).strip()
        return None

    @classmethod
    def _is_negated_uncertainty(cls, value):
        """该字段的取值是否表达「没有不确定」。

        两步，缺一不可：
          1) 先剥尾部标点（模型常写「无。」，标点不该让否定变成肯定）；
          2) 再要求**整值**落在否定集合里。

        **绝不能用前缀匹配**：「没有看清」「暂无法判断」都以否定词开头，
        语义却是**真的看不清**。第 68 轮实测前缀匹配把 4/7 条读反了。
        """
        if value is None:
            return False
        stripped = value.strip().strip(cls._TRAILING_PUNCT)
        return stripped in cls._NEGATED_VALUES

    @classmethod
    def classify_text(cls, text):
        """把描述分为 observation / inference / unknown 三类。

        规则保守：出现「不确定」类词优先判 unknown；出现推测词判 inference；
        其余判 observation。这不是真值判断，只是把措辞如实分级。

        **第 66 轮**：结构化输出自带「不确定：」字段，契约要求「没有就写无」，
        纯子串匹配把「不确定：无」也判 unknown（真实运行 16/18 塌缩）。

        **第 67 轮**：残留两种误判，根因相同——把字段标签/别的字段取值当成语义：
          「不确定：无。」带句号；「关注：不确定」是关注取值。
          现在结构化输出只按「描述」正文 + 「不确定」字段取值判级。

        **第 68 轮**：否定判定改用**整值**集合（前缀匹配把「没有看清」读反），
        「描述」标签允许明确前缀（L4 的「（材料不全）」）。
        """
        if not isinstance(text, str) or not text.strip():
            return "unknown"
        field = cls._uncertainty_field(text)
        description = cls._description_field(text)
        if field is None and description is None:
            body = text
        else:
            if field is not None and not cls._is_negated_uncertainty(field):
                return "unknown"
            body = description or ""
        if any(marker in body for marker in cls._UNKNOWN_MARKERS):
            return "unknown"
        if any(marker in body for marker in cls._INFERENCE_MARKERS):
            return "inference"
        return "observation"

    @staticmethod
    def _extract_text(result):
        if isinstance(result, str):
            return result.strip()
        if isinstance(result, dict):
            for key in ("text", "description", "content"):
                value = result.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""

    @staticmethod
    def _fingerprint(text):
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]

    def close(self, timeout_s=5.0, *, drain_timeout_s=None):
        """停止理解线程。

        drain_timeout_s：先等待排队任务处理完再停。CPU 上单次推理实测
        3–16 秒，只等 5 秒会**直接丢掉**已提交的理解任务（实测 19 个
        提交只完成 12 个）。宽限有限，用尽后照常停止，不无限等。
        """
        if drain_timeout_s is not None and float(drain_timeout_s) > 0:
            self.wait_idle(timeout=float(drain_timeout_s), poll=0.05)
        self.stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            self._thread = None
        # 停机时仍留在队列里的任务**必须显式记录**，不能静默消失：
        # 否则事件看上去"从未被理解"，用户无法区分"没有变化"与"算力不够"。
        abandoned = []
        while True:
            item = self._queue.get(timeout=0)
            if item is None:
                break
            abandoned.append(item)
        with self._pending_lock:
            abandoned.extend(self._deferred.values())
            self._deferred.clear()
            self._pending.clear()
            # 第 60 轮（线 C）：停机时仍有待处理材料 = **覆盖缺口**。
            # 只在 worker 计数里记一笔是"静默降级"：重启后事件历史看起来
            # 完好无损。这里按事件记进账目 gaps，随落库一起保全。
            _abandoned_events = {}
            for _item in abandoned:
                if not isinstance(_item, dict):
                    continue
                _eid = _item.get("event_id")
                if not _eid:
                    continue
                _abandoned_events[_eid] = (
                    _abandoned_events.get(_eid, 0) + 1)
            # 注意：record_gap 内部会取 _pending_lock（不可重入），
            # 所以这里只**收集**待记缺口，出锁后再记（否则死锁）。
            _pending_gaps = []
            for _eid, _count in _abandoned_events.items():
                _abandon_ledger = self._event_ledgers.get(_eid)
                if _abandon_ledger is not None:
                    _pending_gaps.append((_eid, _abandon_ledger, _count))
            _leftover = list(self._event_ledgers.items())
        for _eid, _abandon_ledger, _count in _pending_gaps:
            self.record_gap(_eid, _abandon_ledger,
                            kind="abandoned_on_stop",
                            detail={"items": _count})
        # 第 57 轮：停止也必须**先保全再释放**。此前这里直接 clear()，
        # 停机瞬间尚未落地的累计损失就永久消失了（且不计数）。
        # 逐个先落库；失败的计入 ledger_persist_dropped，明确记录受损。
        _stop_failed = 0
        for _event_id, _ledger in _leftover:
            if not self._persist_ledger_snapshot(_event_id, _ledger):
                _stop_failed += 1
                # 第 59 轮：停机落库失败同样要写**事件作用域**标记。
                # 只加 worker 计数的话，进程退出后痕迹就没了，
                # 事件历史看起来仍然完好——那正是任务禁止的"静默"。
                try:
                    self._mark_ledger_damage(
                        _event_id, _ledger,
                        reason="ledger_persist_failed_on_stop")
                except Exception:  # noqa: BLE001
                    pass
        if _stop_failed:
            with self._lock:
                self._stats["ledger_persist_dropped"] = (
                    self._stats.get("ledger_persist_dropped", 0)
                    + _stop_failed)
        with self._pending_lock:
            # 引用与账目随之释放，不留下悬挂引用。
            self._ledger_refs.clear()
            self._event_ledgers.clear()
            self._ledger_gen.clear()
            self._ledger_persist_failures.clear()
        if abandoned:
            with self._lock:
                self._stats["abandoned"] = (
                    self._stats.get("abandoned", 0) + len(abandoned))
                self._stats["last_error"] = "abandoned_on_stop"
            # 记录由调用方在关库前统一写一次：这里再写会产生重复记录
            # （实测同一事件出现两条丢弃记录）。
        # 返回被丢弃的条目本身（不是数量）：调用方要在关库前补写记录。
        return abandoned

    def status(self):
        with self._lock:
            stats = dict(self._stats, queued=self._queue.qsize(),
                         running=bool(self._thread and self._thread.is_alive()))
        with self._pending_lock:
            stats["deferred"] = len(self._deferred)
        # 云端失败细分：只加一个归一结果，不改原有 last_error 文本。
        try:
            from .cloud_errors import classify
            stats["cloud_error"] = classify(stats.get("last_error"))
        except Exception:  # noqa: BLE001
            stats["cloud_error"] = None
        return stats
