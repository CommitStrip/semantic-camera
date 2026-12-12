"""server.py —— 工作台 HTTP 服务：API + 审查时间线 + 告警出口。

内嵌 HTML 零文件 I/O 零路径构造；前端 3 秒轮询刷新。
camera_id 白名单校验（alphanumeric + dash + underscore）——防路径注入。
默认只绑 127.0.0.1（远程访问交 SSH 隧道/反向代理）；
所有状态（区域/事件/模式）均存 SQLite，server 零文件写入。
"""

import base64
import hashlib
import json
import collections
import math
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, quote, unquote

from .environment import EnvironmentStore
from .evidence import EvidenceStore
from .models import build_provider
from .understanding_store import branch_counts, latest_source_fields
from .zones import Grid, normalize_zones, resolve_zone_set
from . import image_io

CAMERA_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]+$")

# ---- C153 车道E：跨窗口追加版本的 progress 白名单（服务端唯一入口） ----
# 只透传 B 车道版本 payload 里这三个键；progress 内部逐字段白名单 + 合法类型 +
# 长度上限，绝不回传原始 payload（items/bindings/processing_fingerprint 等一律
# 丢弃）。字段缺失或坏结构 → 该字段不进响应、键名记入 progress["missing"]，
# phase 缺失/不合法 → "unknown"：**绝不制造阶段**。
_PROGRESS_STRING_FIELDS = {
    "event_end_reason": 64,       # 事件 end_reason（自由文本，仅限长）
    "phase_basis": 64,            # 固定短标识
}
# 版本 payload 自身的身份键（与 progress 同级）：页面按窗口/融合版本号核对来源
_ENVELOPE_PROGRESS_FIELDS = ("window_id", "fusion_version_id")
_PROGRESS_IDENTITY_LIMIT = 128    # fusion.get("window_id"/"version_id")，实测 int 或 str
_PROGRESS_ENUM_FIELDS = {
    "phase": (32, ("first_update", "continuing", "after_close")),
    "event_state_at_write": (16, ("open", "closed")),
}
# 非负整数列（bool 显式拒绝；float 截断为 int，不四舍五入放大）
_PROGRESS_INT_FIELDS = ("prior_understanding_versions", "evidence_ref_count",
                        "bound_frame_count")
# 有限数字或 null（bool 拒绝，NaN/Inf 拒绝）
_PROGRESS_NUMBER_FIELDS = ("event_t_start", "event_t_last", "event_t_end",
                           "evidence_t_min", "evidence_t_max")


def _progress_string(value, limit):
    """长度上限表内的 str（超长截断）；其余类型（含 bool/bytes/容器）→ None。"""
    if isinstance(value, str):
        return value[:limit]
    return None


def _progress_number(value):
    """有限数字 → float；bool / 非数字 / NaN / ±Inf → None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _is_floatish(value):
    """真浮点（含 NaN/±Inf）——用来区分"显式 null 无此值"与"坏浮点值"。"""
    return isinstance(value, float)


def _is_strish(value):
    """真字符串——用来区分"显式 null 无此值"与"空串/坏字符串值"。"""
    return isinstance(value, str)


def _progress_text(value):
    """窗口/融合版本身份：非空 str（超长截断）或非 bool 的 int；其余 → None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value:
        return value[:_PROGRESS_IDENTITY_LIMIT]
    return None


def _progress_count(value):
    """非负整数（bool 拒绝；有限 float 截断为 int；字面数字串照收）；其余 → None。"""
    if isinstance(value, str):
        text = value.strip()
        if not text or not re.fullmatch(r"[+-]?\d+", text):
            return None
        value = int(text)
    number = _progress_number(value)
    if number is None or number < 0:
        return None
    return int(number)


def _public_health_payload(payload):
    """把 health 响应压成可公开的形态：只留脱敏版本。

    为什么需要它：health 同时返回 runtime（本机，含真实路径）与
    runtime_public（脱敏）。这只解决了字段级问题——整份 payload 仍带着
    原始 runtime，一旦被导出/复制/贴到 issue 就泄露。对外导出必须走这里：
    丢掉 runtime，只留 runtime_public，并对整份再做一遍脱敏。

    本机界面照常用原始 payload（它需要真实路径帮用户认来源）。
    """
    from .public_diagnostics import redact_payload
    if not isinstance(payload, dict):
        return {}
    public = {}
    public_runtime = None
    for key, value in payload.items():
        if key == "runtime":
            continue          # 原始 runtime 一律不进公开导出
        if key == "runtime_public":
            public_runtime = value
            continue
        public[key] = value
    if public_runtime is not None:
        public["runtime"] = public_runtime
    elif "runtime" in payload:
        public["runtime"] = redact_payload(payload["runtime"])
    return redact_payload(public)


def bounded_event_progress(payload):
    """把版本 payload 折成工作台可读的最小 progress（白名单 + 类型 + 限长）。

    只认版本 payload 自身的 `window_id`/`fusion_version_id` 与 `progress` 块；
    没有任何身份键、或 progress 不是对象时返回 None（"没有可用 progress" →
    页面显示明确缺失），绝不退化成某一种阶段。返回 dict 时恒有 `phase`
    （合法值或 "unknown"）与 `missing`（缺失/取值不合法的字段名，排序后，
    只含字段名不含值）；真实写入形态里的显式 null 是"无此值"而非缺失。
    """
    if not isinstance(payload, dict):
        return None
    if not any(name in payload for name in ("window_id", "fusion_version_id")):
        return None
    raw = payload.get("progress")
    if not isinstance(raw, dict):
        return None
    out = {}
    missing = []
    for name in _ENVELOPE_PROGRESS_FIELDS:
        if name not in payload:
            missing.append(name)
            continue
        parsed = _progress_text(payload[name])
        out[name] = parsed                       # 显式 null = "无此值"，不猜
        if parsed is None and _is_strish(payload[name]):
            missing.append(name)                 # 空串/纯空白是坏值，如实记为缺失
    for name, limit in _PROGRESS_STRING_FIELDS.items():
        if name not in raw:
            missing.append(name)
            continue
        parsed = _progress_string(raw[name], limit)
        out[name] = parsed                       # 显式 null = "无此值"，不猜
        if parsed is None and _is_strish(raw[name]):
            missing.append(name)                 # 用字符串冒充缺失 ≠ 真缺失
    for name, (limit, values) in _PROGRESS_ENUM_FIELDS.items():
        if name not in raw:
            missing.append(name)
            continue
        value = raw[name]
        if isinstance(value, str) and value in values:
            out[name] = value[:limit]
        else:
            missing.append(name)
    for name in _PROGRESS_INT_FIELDS:
        if name not in raw:
            missing.append(name)
            continue
        parsed = _progress_count(raw[name])
        if parsed is None:
            missing.append(name)
        else:
            out[name] = parsed
    for name in _PROGRESS_NUMBER_FIELDS:
        if name not in raw:
            missing.append(name)
            continue
        parsed = _progress_number(raw[name])
        out[name] = parsed                       # 显式 null = "无此值"，不猜
        if parsed is None and _is_floatish(raw[name]):
            missing.append(name)                 # NaN/±Inf 是坏值，如实记为缺失
    out.setdefault("phase", "unknown")     # 缺失/坏值一律"未记录"，不猜阶段
    out["missing"] = sorted(missing)
    return out


# 工作台页面：优先读独立文件（便于单独编辑与审查）；文件缺失时回退到
# 打包内置的只读副本，避免安装包白屏。
def _recording_ref_view(row):
    """录像引用 → 前端视图：播放地址带媒体片段（#t=起,止，单位秒）。"""
    item = {key: row[key] for key in (
        "ref_id", "camera_id", "segment_start", "offset_start_s",
        "offset_end_s", "t_start", "t_end", "align", "state")}
    item["segment"] = os.path.basename(str(row["segment_path"]))
    item["url"] = "/api/convergence/recording/%s#t=%.1f,%.1f" % (
        quote(str(row["ref_id"]), safe=""), float(row["offset_start_s"]),
        float(row["offset_end_s"]))
    return item


def _load_index_html():
    """按需读取入口页面；文件缺失或不可读返回 None（由调用方回退）。

    不再在导入期把整页 HTML（以及它的版本号）固化进模块：界面资源随安装
    目录变化，指针必须每次请求重新解析，否则升级后仍会给出旧资源地址。
    """
    try:
        from . import ui_assets
        return ui_assets.index_html()
    except Exception:  # noqa: BLE001
        return None


_INDEX_HTML_FALLBACK = r'''<!DOCTYPE html><html lang="zh-CN"><head>
<meta charset="utf-8"><title>语义摄像头 · 工作台</title></head>
<body><p>界面文件缺失，请重新安装。</p></body></html>'''


# 逐相机运行状态与检测能力：固定词表，值守线程写入、工作台读取。
RUNTIME_STATES = ("connecting", "online", "degraded", "stopped")
CAPABILITY_STATES = ("alerting", "monitor_only", "detector_unavailable")

# 固定 issue code → 固定中文动作。工作台故障只走这一条出口：不回显 source、
# RTSP 凭据、模型绝对路径或原始异常正文（异常正文可能夹带 URL 与磁盘布局）。
ISSUE_ACTIONS = {
    "source_open_failed": "检查相机电源、网线与地址后等待自动重连",
    "source_read_failed": "检查网络与相机供电；持续失败请重启相机",
    # 文件源（回放/演示）故障原因与网络相机不同：文件不存在、被移动或编码
    # 损坏，套用“检查网络与供电”会把人引到错误方向。
    "file_source_open_failed": "检查视频文件是否存在且可读；修好后等待自动重连",
    "file_source_read_failed": "检查视频文件是否完整可解码；读完会自动从头继续",
    # 数据面故障：审查段或管理员事件没能写进本机数据库。与源/检测故障分开，
    # 因为它的影响是"告警真值缺失"，而快路径本身仍可能在正常出图。
    "persistence_degraded": "审查段或告警未能写入本机数据库；检查磁盘空间与数据库可写性",
    "detector_missing": "把检测模型放到配置路径后重启值守",
    "detector_load_failed": "确认模型文件完整且 onnxruntime 可用后重启值守",
    "workbench_port_in_use": "关闭占用该端口的程序，或用 --port 改用其它端口",
}

_STATE_HINTS = {
    "connecting": "连接中：正在建立视频源连接",
    "online": "在线",
    "degraded": "断流：视频源未能打开或读取失败",
    "stopped": "已停止：值守线程已退出",
}
_CAPABILITY_HINTS = {
    "alerting": "检测告警已启用",
    "monitor_only": "仅预览：管理员未启用检测器",
    "detector_unavailable": "检测不可用：模型缺失或加载失败",
}


def issue(code):
    """固定 issue code → 去凭据的结构化 issue；未知 code 绝不回显原文。"""
    action = ISSUE_ACTIONS.get(code)
    if action is None:
        return None
    return {"code": code, "action": action}


def _hint(state, capability, problem, persistence=None):
    """一句简短可操作中文提示：状态 + 能力，有故障时以动作收尾。

    数据面故障（写不进库）与源/检测故障可以同时存在，因此单独追加，不被
    源侧提示遮住——否则"画面正常但告警没落库"会看不出来。
    """
    if state == "stopped":
        return _STATE_HINTS["stopped"]
    if problem is not None:
        base = f"{_STATE_HINTS[state]}；{problem['action']}"
    else:
        base = f"{_STATE_HINTS[state]}；{_CAPABILITY_HINTS[capability]}"
    if persistence is not None:
        base = f"{base}；{persistence['action']}"
    return base


class CameraRuntimeRegistry:
    """逐相机运行/能力状态的线程安全真值（工作台健康提示的唯一来源）。

    所有已配置相机在构造时即登记为 ``connecting``；检测能力默认取最小能力
    ``monitor_only``——注册表自身绝不推断 ``alerting``，只有值守线程按配置与
    加载结果写入。快照只含固定状态、固定 issue code 与固定中文动作。
    """

    def __init__(self, camera_ids):
        ids = [str(camera_id) for camera_id in camera_ids]
        if len(ids) != len(set(ids)):
            raise ValueError("camera ids must be unique")
        self._lock = threading.Lock()
        self._order = sorted(ids)
        self._cameras = {
            camera_id: {"camera": camera_id, "state": "connecting",
                        "capability": "monitor_only", "issue": None,
                        "detector_issue": None,
                        "persistence_issue": None}
            for camera_id in ids}

    def _write(self, camera_id, **fields):
        with self._lock:
            try:
                entry = self._cameras[str(camera_id)]
            except KeyError as exc:
                raise KeyError(f"unknown camera: {camera_id}") from exc
            entry.update(fields)

    def _set_state(self, camera_id, state, problem):
        if state not in RUNTIME_STATES:
            raise ValueError(f"unknown runtime state: {state!r}")
        self._write(camera_id, state=state, issue=problem)

    def starting(self, camera_id):
        """值守线程已开始建立视频源连接。"""
        self._set_state(camera_id, "connecting", None)

    def online(self, camera_id):
        """视频源已打开且帧可读；清除源侧 issue（读失败恢复也走这里）。"""
        self._set_state(camera_id, "online", None)

    def degraded(self, camera_id, code):
        """源打开或读取失败：进入 degraded 并挂固定 issue。"""
        problem = issue(code)
        if problem is None:
            raise ValueError(f"unknown issue code: {code!r}")
        self._set_state(camera_id, "degraded", problem)

    def detector(self, camera_id, capability, code=None):
        """按配置或加载结果改写检测能力；``code`` 仅在不可用时给出。"""
        if capability not in CAPABILITY_STATES:
            raise ValueError(f"unknown capability: {capability!r}")
        self._write(camera_id, capability=capability,
                    detector_issue=issue(code))

    def persistence(self, camera_id, code=None):
        """数据面故障：审查段/告警写入失败（``code`` 为 None 表示恢复正常）。

        与源状态解耦：源可以在线出图，同时告警真值写不进去。这里的失败必须
        可见——不得只留在监控线程的内部计数里。未知 code 照旧 fail-closed，
        健康面只出固定词表，绝不臆造文案。
        """
        problem = issue(code)
        if code is not None and problem is None:
            raise ValueError(f"unknown issue code: {code!r}")
        self._write(camera_id, persistence_issue=problem)

    def stopped(self, camera_id):
        """值守线程已退出：源侧故障随之消失，检测配置事实保留。"""
        self._set_state(camera_id, "stopped", None)

    def snapshot(self):
        """API 就绪快照：逐相机状态与固定中文提示，不含任何凭据或路径。"""
        with self._lock:
            cameras = []
            for camera_id in self._order:
                entry = self._cameras[camera_id]
                problem = entry["issue"] or entry["detector_issue"]
                persistence = entry.get("persistence_issue")
                hint = _hint(entry["state"], entry["capability"], problem,
                             persistence)
                detector_problem = entry["detector_issue"]
                if (entry["state"] != "stopped" and entry["issue"] is not None
                        and detector_problem is not None):
                    hint += (f"；{_CAPABILITY_HINTS[entry['capability']]}"
                             f"；{detector_problem['action']}")
                cameras.append({
                    "camera": entry["camera"],
                    "state": entry["state"],
                    "capability": entry["capability"],
                    "issue": dict(problem) if problem is not None else None,
                    "detector_issue": (dict(detector_problem)
                                       if detector_problem is not None else None),
                    "persistence_issue": (dict(persistence)
                                          if persistence is not None else None),
                    "hint": hint,
                })
        return {"cameras": cameras, "count": len(cameras)}


def _encode_notify_cursor(row):
    """游标=上一页末行 (created_at, notification_id) 的不透明编码。"""
    raw = json.dumps([row["created_at"], row["notification_id"]],
                     separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_notify_cursor(token):
    """非法游标一律 ValueError（路由层 400），绝不进入查询。

    严格校验：编码形态（urlsafe base64 的 JSON 二元组）、大小上限、时间戳
    必须是**有限**数（NaN/±Infinity 一律拒绝，json 扩展面也挡）、标识必须是
    受控字符串（长度上限、无路径分隔符）。任何不合格输入在进数据库之前拒绝。
    """
    if not isinstance(token, str) or not token or len(token) > 512:
        raise ValueError("invalid cursor")
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
    except Exception:
        raise ValueError("invalid cursor")
    try:
        data = json.loads(raw)
    except Exception:
        raise ValueError("invalid cursor")
    if (not isinstance(data, list) or len(data) != 2
            or isinstance(data[0], bool)
            or not isinstance(data[0], (int, float))
            or not isinstance(data[1], str) or not data[1]
            or len(data[1]) > 200
            or "/" in data[1] or "\\" in data[1]):
        raise ValueError("invalid cursor")
    if not math.isfinite(float(data[0])):
        raise ValueError("invalid cursor")
    return (float(data[0]), data[1])


# ---- C-139 §5：用户追溯（分支行来源展开 + 当前/历史 + 证据诚实） -------------

# 分支 kind → 中文类别标注（词表外原样展示，不冒充翻译）。
BRANCH_KIND_LABELS = {
    "panorama": "全景理解",
    "relation_crop": "关系局部",
    "change_region": "变化区域",
}


def _norm_branch_key_text(value):
    """与理解仓 _norm_branch_key 同规则（list/tuple 逐段 '|' 连接）。

    摘要分支行的键即此形状；增强回放必须产出同一键才能对上行。
    """
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "|".join("" if p is None else str(p) for p in value)
    return str(value)


def _short_code(value, limit=14):
    """run/config 身份短码：超长截断保留尾 4 位（确定性，不编造）。"""
    text = "" if value is None else str(value)
    if len(text) <= limit:
        return text
    return text[:limit - 5] + "…" + text[-4:]


def _branch_entry_fields(entry):
    """单条 l3 记录条目 → 追溯展示字段（C-139 §5 D1/D2）。

    缺失/未知字段如实缺省（None/空表），绝不编造：window_key（四元）、
    crop_id、material_id、model_ref、certainty（模型推断/画面确认）、
    detail_code/reason（失败细分）、bbox_norm（如有）、missing_frames
    （缺帧序位，来自 sources[].present=False）。
    """
    if not isinstance(entry, dict):
        return None
    wkey = entry.get("window_key")
    # C141-R2 冻结 §4：身份键三态规范化（与 _crop_evidence_slots 的身份
    # 门同一判定核心）——int/非空 str 合法（规范化字符串形，R1 兼容不变）；
    # None/空串=未记录（如实 None）；bool/float/容器=**畸形** → None——
    # 绝不 str 化成 "None"/"True"/"1.5"/"[]" 后冒充有效身份（下游裁图
    # 证据门据此零 find/零 read + identity_malformed，展示面据此如实缺省）。
    wkey = ([_crop_identity_scalar(p) for p in wkey]
            if isinstance(wkey, list) and len(wkey) == 4 else [])
    sources = entry.get("sources")
    sources = ([s for s in sources if isinstance(s, dict)]
               if isinstance(sources, list) else [])
    obs = entry.get("observation") \
        if isinstance(entry.get("observation"), dict) else {}
    inf = entry.get("inference") \
        if isinstance(entry.get("inference"), dict) else {}
    certainty = obs.get("certainty") or inf.get("certainty") \
        or "model_inferred"
    bbox = entry.get("bbox_norm")
    bkey = entry.get("branch_key")
    material = bkey[6] if isinstance(bkey, (list, tuple)) and len(bkey) > 6 \
        else None
    reason = entry.get("reason")
    return {
        "window_key": wkey,
        "crop_id": _crop_identity_scalar(entry.get("crop_id")),
        "material_id": _crop_identity_scalar(material),
        "model_ref": str(entry.get("model_ref") or ""),
        "certainty": str(certainty),
        "detail_code": (str(entry["error_code"])
                        if entry.get("error_code") else None),
        "reason": (str(reason)
                   if isinstance(reason, str) and reason.strip() else None),
        "bbox_norm": ([float(x) for x in bbox]
                      if isinstance(bbox, (list, tuple)) and len(bbox) == 4
                      else None),
        "missing_frames": [s.get("position") for s in sources
                           if s.get("present") is False],
    }


def authoritative_camera_identity(state, camera):
    """C-139-R2 D1：当前有效身份的唯一权威来源 = runtime 身份注册表。

    只读 ``state.l2._registry``（C-137 §4 冻结：生产接线经
    update/set_camera_identity 维护，发布门禁据此复核）。注册表缺失、
    相机未登记、身份段不全（None/空）→ None——**绝不从保存历史推断**
    （历史只是已发生事实，最后一条记录不冒充当前有效身份）。
    """
    l2_runtime = getattr(state, "l2", None)
    registry = getattr(l2_runtime, "_registry", None)
    if not isinstance(registry, dict):
        return None
    pair = registry.get(str(camera))
    if not isinstance(pair, (tuple, list)) or len(pair) != 2:
        return None
    run_id, config_version = pair
    if run_id in (None, "") or config_version in (None, ""):
        return None
    return {"run_id": str(run_id), "config_version": str(config_version)}


def _effective_gate_reason(l2_recs):
    """当前有效的 L1 门控兜底原因：只有**最新一条** l2 记录自带的
    gate_reason 才算数（C-139-R2 D1：旧 fallback 原因不得附着到其后的
    成功窗口）。最新记录无 gate_reason → None。"""
    recs = [r for r in (l2_recs or ()) if isinstance(r, dict)]
    if not recs:
        return None
    gate = recs[-1].get("gate_reason")
    if isinstance(gate, str) and gate.strip():
        return gate
    return None


# 冻结摘要行中的门控兜底段（build_summary 固定文案；模型文本段恒带
# 「全景：」「局部：」前缀，不会以此开头）。
_GATE_SEGMENT_RE = re.compile(r"^关系识别不可用（.+）$")


def sanitized_summary(summary, l2_recs):
    """重建摘要行：门控兜底原因只反映当前有效的那条（C-139-R2 D1）。

    store 的 build_summary 取「最新一条带 gate_reason 的记录」，旧失败
    原因会残留在其后成功窗口的摘要里。这里按段拆开、剔除全部门控段，
    再按最新 l2 记录的真实 gate_reason 决定是否原位放回——位置（计数段
    之后）与文案保持冻结形状，绝不改写其它段。
    """
    segments = (summary if isinstance(summary, str) else "").split("；")
    kept = []
    gate_index = None
    for seg in segments:
        if _GATE_SEGMENT_RE.match(seg.strip()):
            if gate_index is None:
                gate_index = len(kept)
            continue
        kept.append(seg)
    gate = _effective_gate_reason(l2_recs)
    if gate is not None:
        if gate_index is None:
            gate_index = 1 if (kept and kept[0].startswith("分支 ")) else 0
        kept.insert(gate_index, "关系识别不可用（" + gate + "）")
    return "；".join(kept)


# 融合版本 frame_refs 白名单（C-139 §3 冻结字段：frame_id/t_ms/time_kind/
# bbox/coord_space/crop_ref/stable_ref）；逐字段类型与长度约束，绝不透传
# 路径/凭据/base64 等非受控负载。
_FRAME_REF_KEYS = ("frame_id", "t_ms", "time_kind", "coord_space",
                   "crop_ref", "stable_ref", "bbox_norm")
_FRAME_REF_TEXT_LIMIT = 160
_FRAME_REF_MAX_ENTRIES = 32


def _sanitize_frame_refs(value, limit=_FRAME_REF_MAX_ENTRIES):
    """l4 记录的 frame_refs → 受控白名单行（JSON-safe；未知字段丢弃）。"""
    if not isinstance(value, (list, tuple)):
        return []
    rows = []
    for ref in list(value)[:limit]:
        if not isinstance(ref, dict):
            continue
        row = {}
        for key in _FRAME_REF_KEYS:
            if key not in ref:
                continue
            raw = ref[key]
            if key == "bbox_norm":
                row[key] = ([float(x) for x in raw]
                            if isinstance(raw, (list, tuple))
                            and len(raw) == 4
                            and all(isinstance(x, (int, float))
                                    and not isinstance(x, bool)
                                    and math.isfinite(float(x))
                                    for x in raw) else None)
            elif raw is None:
                row[key] = None
            elif isinstance(raw, bool):
                continue
            elif isinstance(raw, int):
                row[key] = raw
            elif isinstance(raw, float):
                row[key] = raw if math.isfinite(raw) else None
            elif isinstance(raw, str):
                row[key] = raw[:_FRAME_REF_TEXT_LIMIT]
        rows.append(row)
    return rows


def _fusion_history_rows(l4_hist, cur_pair, limit=32):
    """C-140 §3：l4 原史 → 融合版本历史分列行。

    每条带 version_id 的 l4 记录一行（保持原史顺序，最旧在前，尾部有界）：
    version_id/status/window_id + run/config 短码 + is_current——记录
    window_key 身份与权威身份（runtime 注册表）匹配才 True；记录无
    window_key（身份未记录）或无权威身份 → False，**不冒充当前**。
    """
    rows = []
    for rec in l4_hist:
        if not isinstance(rec, dict) or rec.get("version_id") is None:
            continue
        wkey = rec.get("window_key")
        wkey = ([str(p) for p in wkey]
                if isinstance(wkey, list) and len(wkey) == 4 else [])
        rows.append({
            "version_id": str(rec["version_id"]),
            "status": str(rec.get("status") or "unknown"),
            "window_id": wkey[3] if wkey else None,
            "run_short": _short_code(wkey[1]) if wkey else None,
            "config_short": _short_code(wkey[2]) if wkey else None,
            "is_current": bool(cur_pair is not None and wkey
                               and (wkey[1], wkey[2]) == cur_pair),
        })
    return rows[-limit:] if limit and len(rows) > limit else rows


# ---- C141：独立裁图资产接口 + 分支三序位证据 -------------------------------

# asset_id = 归档内容 sha256（64 位小写 hex）；对外只收 asset_id，绝不收路径。
ASSET_ID_RE = re.compile(r"^[0-9a-f]{64}$")

# evidence 三序位（API/索引 slot 值）→ sources[].position 的规范序位。
# l3 原始记录实测形状：position 是 int 0/1/2（0=previous、1=current、
# 2=next）——符号位 "prev"/"cur"/"next" 在数据里不存在，绝不用其匹配。
_EVIDENCE_SLOTS = (("previous", 0), ("current", 1), ("next", 2))


def _normalized_slot_position(value):
    """sources[].position → 规范序位 int 0/1/2；其余值忽略（None）。

    接受 int 0/1/2 与数字字符串 "0"/"1"/"2"（规范化后等值）；bool 与
    其它值一律忽略——绝不把未知 position 映射到某个序位（否则整序位
    证据失真，宁可 frame_absent/查不到也不误配）。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value in (0, 1, 2):
        return value
    if isinstance(value, str) and value in ("0", "1", "2"):
        return int(value)
    return None

# 裁图服务未接线哨兵：与显式 None（已接线但不可用）区分。未接线（属性
# 不存在）→ 分支行保持既有形状（无 evidence 键，既有契约一字不动）；
# 已接线但不可用/异常 → evidence 段结构化降级 available=false，页面显示
# 占位文案，绝不崩溃、绝不冒充。
_CROP_SERVICE_NOT_WIRED = object()


def _safe_t_capture(value):
    """t_capture_ms 白名单化：有限数值原样，其余（bool/NaN/类型不符）None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(float(value)) else None
    except (TypeError, ValueError):
        return None


def _identity_aware_summary(state, camera):
    """C141：B 的身份感知摘要接线（鸭子类型可选）。

    ``state.l2.understanding_summary(camera)`` 存在且返回非空字符串 →
    原文优先（「有 N 条结果保存失败（未持久化）」「正在分析/暂无当前
    结果」等语义由 B 的实现带来，此处不改写、不再做门控段清理）；方法
    缺失/异常/空串 → None（调用方回退既有 ustore 摘要行为）。
    """
    summarizer = getattr(getattr(state, "l2", None),
                         "understanding_summary", None)
    if not callable(summarizer):
        return None
    try:
        text = summarizer(camera)
    except Exception:
        return None
    if isinstance(text, str) and text.strip():
        return text
    return None


# C141 集成修复：A 的索引/v2 校验把 branch 冻结为枚举
# ``"panorama"|"local"``（B 提交侧局部分支统一 "local"，精确子类经
# crop_id 内 ":chg:" 可追溯）。理解仓分支行的 kind 值域含
# relation_crop/change_region 等子类标签——原样透传会与索引的 "local"
# 不相等 → find 永远查不中（branch 词表不一致 = 关联失配）。过滤前必须
# 规范化到冻结枚举；无法归类的 kind 不带 branch 键过滤——宁可不按
# branch 过滤，不得用错误值过滤。不改 A 的枚举、不改 B 的提交侧。
_BRANCH_LOCAL_KINDS = frozenset({"local", "relation_crop", "change_region"})


def _branch_enum_for_filter(kind):
    """理解分支 kind → A 索引冻结枚举（"panorama"|"local"|None）。"""
    text = str(kind or "").strip()
    if text == "panorama":
        return "panorama"
    if text in _BRANCH_LOCAL_KINDS:
        return "local"
    return None


# C141-R1 修阻塞 3/4：归档 provenance ↔ 索引条目 ↔ 查询 三方身份复核。
# 完整冻结身份键「存在即比」；核心键缺一即视为归档身份不完整。B 提交侧
# provenance 携带 int（material_id=610/frame_id=9），服务侧派生字符串——
# 等值必须跨 int/str 形状按规范字符串比较（与 A 侧 find 的过滤等值同一
# 规范：int/str → 字符串形；bool/float/容器绝不可比）。
_CROP_IDENTITY_KEYS = ("run_id", "config_version", "material_id",
                       "window_id", "branch", "crop_id", "frame_id", "slot")
_CROP_IDENTITY_CORE = ("camera_id", "run_id", "config_version",
                       "material_id", "crop_id", "frame_id")


def _crop_identity_scalar(value):
    """身份标量规范化：int/str → 规范字符串形（可比较）；空串/bool/
    float/None/复合类型 → None（未记录、不可比、不可信）。"""
    if type(value) is int:
        return str(value)
    if type(value) is str and value:
        return value
    return None


def _crop_identity_slot_state(value):
    """C141-R2 冻结 §4：身份标量三态分类（与 _crop_identity_scalar 同一
    判定核心——"ok" ⇔ 规范化后可比）：
    - "ok"：int（非 bool）或非空 str → 合法身份（规范化字符串形）；
    - "missing"：键缺省/None/空串 → 未记录（R1 identity_unrecorded 语义
      不变）；
    - "malformed"：bool/float/容器等**在场但类型非法** → 绝不 str 化为
      有效身份（R1 的"不可比"收紧为"非法→零 find/零 read+如实状态"，
      如实 identity_malformed / frame_identity_malformed）。"""
    if type(value) is int or (type(value) is str and value):
        return "ok"
    if value is None or type(value) is str:
        return "missing"
    return "malformed"


def _crop_identity_verdict(provenance, entry, camera_id):
    """三方身份复核 → None（一致）或固定错误码（绝不泄露差异细节）。

    - "asset_incomplete"：归档 provenance 或索引条目缺核心身份键
      （camera_id/run_id/config_version/material_id/crop_id/frame_id）
      ——身份链无法核验，宁可拒绝不冒认；
    - "asset_identity_mismatch"：camera 三方不等值，或任一身份键
      （存在即比）两两值不等/单边缺失（单边缺失 = 另一侧声称的身份
      得不到对方佐证，一律不容）。
    """
    if not isinstance(provenance, dict) or not isinstance(entry, dict):
        return "asset_incomplete"
    if any(_crop_identity_scalar(provenance.get(k)) is None
           for k in _CROP_IDENTITY_CORE):
        return "asset_incomplete"
    if any(_crop_identity_scalar(entry.get(k)) is None
           for k in _CROP_IDENTITY_CORE):
        return "asset_incomplete"
    cam_prov = _crop_identity_scalar(provenance.get("camera_id"))
    cam_entry = _crop_identity_scalar(entry.get("camera_id"))
    cam_query = _crop_identity_scalar(camera_id)
    if cam_prov != cam_entry or cam_prov != cam_query:
        return "asset_identity_mismatch"
    for key in _CROP_IDENTITY_KEYS:
        left = _crop_identity_scalar(provenance.get(key))
        right = _crop_identity_scalar(entry.get(key))
        if left is None and right is None:
            continue          # 双方均未记录该键（v1 旧档合法缺省）→ 无从比对
        if left is None or right is None or left != right:
            return "asset_identity_mismatch"
    return None


def _crop_evidence_slots(camera, row, crop_service):
    """C141 + C141-R1：单分支三序位证据段（previous/current/next）。

    数据源 = ``crop_service.find(camera, 完整身份等值过滤, limit=1)``——
    过滤键与 A 的索引条目身份键对齐（run_id/config_version/window_id/
    branch/crop_id/material_id/slot/frame_id；branch 经
    _branch_enum_for_filter 规范化到冻结枚举 "panorama"|"local"）。规则：
    - 完整身份必备才查询（C141-R1 修阻塞 4）：window_key 四元 + branch
      （规范化枚举）+ crop_id + material_id 齐全；缺任一 → 全序位
      missing（reason=identity_unrecorded），零 find 调用、不借图——
      绝不用部分身份宽松过滤跨身份捞资产；
    - C141-R2 冻结 §4 分支级身份门（先于任何 find/read，零查询）：
      身份键**在场但类型非法**（bool/float/容器——绝不 str 化成 "True"/
      "1.5"/"[]" 后当有效身份）→ 全序位 missing(identity_malformed)；
      window_key[0]（相机）≠ 请求相机 → 全序位 missing(camera_mismatch)
      ——绝不查询他相机索引（同 run/config/窗口也不借）；
    - 该序位帧在分支 sources 里缺席/标记缺失 → missing(frame_absent)，
      绝不以当前帧冒充缺失邻帧（sources[].position 按规范序位 int 0/1/2
      匹配——0=previous、1=current、2=next，数字字符串等值，其它值忽略）；
    - 源帧身份必备（C141-R1）：该序位 source 的 frame_id 缺失/null →
      missing(frame_identity_unrecorded)，不查询——同窗异帧绝不借图；
      frame_id 在场但类型非法 → missing(frame_identity_malformed)
      （C141-R2 收紧，同样零查询）；frame_id 合法 → 作为过滤键传入 find；
    - find 命中 → status 原样透传（saved/pending/failed/dropped 与 A 的
      耐久提交不确定态 commit_uncertain——索引条目/服务真实状态原样并列
      透传，绝不映射成 missing/saved/failed），仅 saved 给 asset_id，
      reason 透传索引固定码；saved 命中后经 crop_service.read（既有验证
      读取）取归档 provenance 做索引↔归档二次全身份复核（相机+身份键+
      frame_id），不符 → 该序位 failed(identity_mismatch)，绝不展示资产；
    - C141-R3 冻结 §2 内存耐久状态并列查询：每序位 find 之后调用
      ``crop_service.commit_status(camera, 九元 identity)``（A 的有界只读
      内存任务表查询，零磁盘；九元=camera/run/config/material/window/
      branch/crop/frame_id/slot，键名与索引条目身份键一致；身份门与帧门
      保证齐备后才调用，缺帧序位不查询）。真实链路 find 永不返回
      commit_uncertain（索引行只存 saved/failed），内存不确定必须由此
      合成对用户可见：
      · 返回 commit_uncertain 且 find 命中 saved → 序位
        commit_uncertain（reason=index_saved_commit_uncertain——「索引行
        已可读但耐久未确认」），不给 asset_id、绝不触发 read；
      · 返回 commit_uncertain 且 find 无命中 → 序位 commit_uncertain
        （reason=None），**绝不降级 not_in_index/missing**；
      · {"status": None}（匹配任务无不确定）/ None（无匹配，或重启后
        内存状态已失去）→ 走既有逻辑（命中展示/not_in_index，重启后
        saved 照常展示，绝不伪造不确定）；
      · 服务无 commit_status 方法（鸭子缺失）→ 跳过该查询，既有逻辑
        不回归（结构化降级不回归）；调用异常随整段结构化降级；
    - 帧在但索引查不到 → missing(not_in_index)（如实缺省；四态接通与
      否以索引/服务真实状态为准，绝不把「索引无」冒充成其它状态）；
    - 服务异常 → 整段 {"available": false,
      "reason": "crop_service_unavailable"}（结构化降级，绝不 500）。

    历史分支身份齐全照常查询展示（行身份标注已有 is_current/历史短码），
    不冒充当前。
    """
    slots = {}
    wkey_raw = row.get("window_key")
    wkey_parts = (list(wkey_raw)
                  if isinstance(wkey_raw, list) and len(wkey_raw) == 4
                  else [])
    # C141-R2 冻结 §4：逐键三态规范化——int/非空 str 合法（规范化字符串
    # 形，R1 兼容不变）；None/空串=未记录；bool/float/容器=畸形（R1 的
    # str() 宽容在此收紧：绝不让 None/True/[]/1.5 变 "None"/"True"/"[]"/
    # "1.5" 后当有效身份去查询索引）。
    wkey = [_crop_identity_scalar(p) for p in wkey_parts]
    branch_enum = _branch_enum_for_filter(row.get("kind"))
    crop_id = _crop_identity_scalar(row.get("crop_id"))
    material_id = _crop_identity_scalar(row.get("material_id"))
    # C141-R1：完整身份四件套（窗口三元 + 规范化 branch + 裁图 + 材料）
    # 缺一 → 本分支身份未记录：全序位 identity_unrecorded，零查询。
    complete = (len(wkey) == 4 and all(p is not None for p in wkey)
                and branch_enum is not None
                and crop_id is not None and material_id is not None)
    # C141-R2 冻结 §4 分支级身份门（先于任何 find/read）：
    # - 畸形（在场但类型非法）→ identity_malformed；
    # - 跨相机（window_key[0] 合法但不等于请求相机）→ camera_mismatch，
    #   绝不查询他相机索引；跨相机优先于缺省（更具体、不可被缺省键掩盖，
    #   零查询结论相同）；
    # - 缺省（键缺省/None/空串）→ identity_unrecorded（R1 语义不变）。
    if any(_crop_identity_slot_state(p) == "malformed"
           for p in wkey_parts) \
            or _crop_identity_slot_state(row.get("crop_id")) == "malformed" \
            or _crop_identity_slot_state(row.get("material_id")) \
            == "malformed":
        gate_reason = "identity_malformed"
    elif len(wkey) == 4 and wkey[0] is not None \
            and wkey[0] != str(camera):
        gate_reason = "camera_mismatch"
    elif not complete:
        gate_reason = "identity_unrecorded"
    else:
        gate_reason = None
    base = ({"run_id": wkey[1], "config_version": wkey[2],
             "window_id": wkey[3], "branch": branch_enum,
             "crop_id": crop_id, "material_id": material_id}
            if complete else {})
    sources = row.get("sources")
    sources = ([s for s in sources if isinstance(s, dict)]
               if isinstance(sources, list) else [])
    by_pos = {}
    for src in sources:
        # C141 集成修复：position 按规范序位（int 0/1/2，数字字符串等值）
        # 匹配——其它值忽略，绝不错配序位。
        pos = _normalized_slot_position(src.get("position"))
        if pos is not None:
            by_pos.setdefault(pos, src)
    try:
        for slot_name, pos in _EVIDENCE_SLOTS:
            src = by_pos.get(pos)
            t_capture = _safe_t_capture(
                src.get("t_capture_ms") if isinstance(src, dict) else None)
            if gate_reason is not None:
                # C141-R2：分支级身份门（畸形/跨相机/缺省）——零 find/
                # 零 read，序位按固定状态如实（绝不借图）。
                slots[slot_name] = {"asset_id": None, "status": "missing",
                                    "reason": gate_reason,
                                    "t_capture_ms": t_capture}
                continue
            if src is None or src.get("present") is False:
                slots[slot_name] = {"asset_id": None, "status": "missing",
                                    "reason": "frame_absent",
                                    "t_capture_ms": t_capture}
                continue
            frame_id = src.get("frame_id") if isinstance(src, dict) else None
            frame_state = _crop_identity_slot_state(frame_id)
            if frame_state != "ok":
                # C141-R1/R2：源帧身份未记录（缺省/None/空串）或畸形
                # （bool/float/容器——绝不 str 化为有效帧身份）——同窗
                # 异帧绝不借图，零查询。
                slots[slot_name] = {"asset_id": None, "status": "missing",
                                    "reason": ("frame_identity_malformed"
                                               if frame_state == "malformed"
                                               else
                                               "frame_identity_unrecorded"),
                                    "t_capture_ms": t_capture}
                continue
            entry = None
            # C141-R3：过滤键整段复用——find 的持久索引事实与
            # commit_status 的内存九元身份同一规范形（过滤键用规范化
            # 字符串形（int 9 → "9"），与 A 侧 int/str 规范化等值同一规范）。
            filters = dict(base, slot=slot_name,
                           frame_id=_crop_identity_scalar(frame_id))
            hits = crop_service.find(camera, dict(filters), limit=1)
            if hits and isinstance(hits[0], dict):
                entry = hits[0]
            status = (str(entry.get("status") or "missing")
                      if entry is not None else None)
            # C141-R3 冻结 §2：内存耐久提交状态查询（A 的有界只读接口，
            # 锁内短临界、零磁盘——find 的持久索引事实与进程内
            # commit_uncertain 可同时诚实表达，互不伪造）。服务无该方法
            # （鸭子缺失）→ 跳过该查询走既有逻辑（结构化降级不回归）；
            # 身份门/帧门已在上方拦截，九元身份到此必齐。
            commit_info = None
            commit_fn = getattr(crop_service, "commit_status", None)
            if callable(commit_fn):
                commit_info = commit_fn(camera,
                                        dict(filters, camera_id=camera))
            if (isinstance(commit_info, dict)
                    and commit_info.get("status") == "commit_uncertain"
                    and (entry is None or status == "saved")):
                # 内存 commit_uncertain 合成可见状态：
                # - 索引行已可读（saved 命中）→ 附注固定码
                #   index_saved_commit_uncertain（DOM 标「索引行已可读但
                #   耐久未确认」），不给 asset_id、绝不触发 read——耐久
                #   未确认前绝不展示像素；
                # - 索引无行 → 同为 commit_uncertain，绝不降级成
                #   not_in_index/missing（内存不确定对用户必须可见）。
                # 索引 failed/pending/dropped 等其它持久事实照既有逻辑
                # 透传（持久事实与内存状态并列，不互相覆盖）。
                slots[slot_name] = {"asset_id": None,
                                    "status": "commit_uncertain",
                                    "reason": ("index_saved_commit_uncertain"
                                               if entry is not None else None),
                                    "t_capture_ms": t_capture}
                continue
            if entry is None:
                slots[slot_name] = {"asset_id": None, "status": "missing",
                                    "reason": "not_in_index",
                                    "t_capture_ms": t_capture}
                continue
            # C141-R2 冻结 §2：索引条目 status 原样透传——含 A 的耐久
            # 提交不确定态 commit_uncertain（与 saved/pending/failed/
            # dropped 并列的可见状态；绝不映射成 missing/saved/failed，
            # 也绝不因此给 asset_id 或触发读取——权威真相=索引文件本身，
            # 页面对其显示「提交待确认」占位而非假错误/假缩略图）。
            reason = entry.get("reason")
            reason = (str(reason) if isinstance(reason, str)
                      and reason.strip() else None)
            asset_id = None
            if status == "saved":
                asset_id = (str(entry["asset_id"])
                            if entry.get("asset_id") else None)
                reason = None
                # C141-R1：索引↔归档二次全身份复核——经既有验证读取取
                # 归档 provenance，与索引条目及本分支相机逐键复核；不符
                # → failed(identity_mismatch)，绝不展示错归属资产。
                record = crop_service.read(asset_id)
                metadata = (record.get("metadata")
                            if isinstance(record, dict) else None)
                prov = (metadata.get("provenance")
                        if isinstance(metadata, dict) else None)
                if _crop_identity_verdict(prov, entry, camera) is not None:
                    slots[slot_name] = {"asset_id": None, "status": "failed",
                                        "reason": "identity_mismatch",
                                        "t_capture_ms": t_capture}
                    continue
            slots[slot_name] = {"asset_id": asset_id, "status": status,
                                "reason": reason, "t_capture_ms": t_capture}
    except Exception:
        return {"available": False, "reason": "crop_service_unavailable"}
    return {"available": True, "previous": slots["previous"],
            "current": slots["current"], "next": slots["next"]}


def enrich_understanding_view(camera, ustore, summarized, evidence_lookup,
                              current_identity=None,
                              crop_service=_CROP_SERVICE_NOT_WIRED,
                              summary_override=None):
    """C-139 §5 + C-139-R2 D1/D2 + C-140 §3：冻结摘要 → 用户追溯视图。

    - 分支行追加追溯字段（_branch_entry_fields；同 branch_key 后写覆盖，
      与 build_summary 同序同规则回放 l3 原始历史，保证对上行一致）；
    - kind_label 中文类别 + certainty_label（画面确认/模型推断）；
    - evidence_available 由 evidence_lookup(crop_id) 判定（磁盘证据索引
      在场）；有则给受控链接 /api/evidence/<id>，无则 evidence_url=None
      ——页面据实显示「原始裁图尚未保存」，绝不产生失效链接；
    - current_identity：调用方传入的权威身份（authoritative_camera_identity，
      来自 runtime 注册表；此处**绝不**从保存历史推断）。每行标
      ``is_current: bool``（行身份 (run, config) 与权威身份匹配才 True；
      无权威身份或行无身份 → False，不冒充当前）；
    - summary：经 sanitized_summary 重建——旧 fallback 原因不附着到其后
      的成功窗口；
    - fusion：items[].sources 透传（未随版本保存时如实空列表）；并回放
      l4 原始记录补 frame_refs（frame_id/时间/坐标体系等受控白名单字段，
      无则空列表——绝不编造帧身份）；同条记录回放窗口身份 → run/config
      短码 + is_current（C-140 §3，与权威身份匹配才 True）；
    - fusion_history：l4 原史逐版本分列行（_fusion_history_rows）——页面
      据此把当前身份版本留当前区、历史身份版本标「历史」入历史区。
    - C141 crop_service：未接线（哨兵）→ 分支行保持既有形状（无 evidence
      键）；接线后每分支附加三序位 evidence 段（_crop_evidence_slots），
      服务不可用/异常 → available=false 结构化降级。
    - C141 summary_override：B 的身份感知摘要（l2.understanding_summary）
      优先原文采用；None/空 → 回退既有 sanitized_summary 行为。
    """
    branches = [dict(row) for row in (summarized.get("branches") or [])
                if isinstance(row, dict)]
    try:
        l2_hist = [r for r in ustore.history(camera, "l2")
                   if isinstance(r, dict)]
    except Exception:
        l2_hist = []
    try:
        l3_hist = [r for r in ustore.history(camera, "l3")
                   if isinstance(r, dict)]
    except Exception:
        l3_hist = []
    try:
        l4_hist = [r for r in ustore.history(camera, "l4")
                   if isinstance(r, dict)]
    except Exception:
        l4_hist = []
    summary = (summary_override
               if isinstance(summary_override, str)
               and summary_override.strip()
               else sanitized_summary(summarized.get("summary"), l2_hist))
    enriched = {}
    for rec in l3_hist:
        results = rec.get("results")
        if isinstance(results, list) and results:
            entries = results
        elif any(k in rec for k in ("branch", "branch_key", "status")):
            entries = [rec]
        else:
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            kind = entry.get("branch") or rec.get("branch") or "unknown"
            key = _norm_branch_key_text(entry.get("branch_key"))
            if not key:
                key = _norm_branch_key_text(
                    [rec.get("window"), kind, entry.get("crop_id")]) \
                    or str(kind)
            fields = _branch_entry_fields(entry)
            if fields is not None:
                enriched[key] = fields
    cur_pair = ((str(current_identity["run_id"]),
                 str(current_identity["config_version"]))
                if isinstance(current_identity, dict)
                and current_identity.get("run_id") is not None
                and current_identity.get("config_version") is not None
                else None)
    any_evidence = False
    for row in branches:
        fields = enriched.get(row.get("branch_key")) or {}
        row.update(fields)
        row["kind_label"] = BRANCH_KIND_LABELS.get(
            str(row.get("kind") or ""), str(row.get("kind") or "未知"))
        certainty = str(fields.get("certainty") or "model_inferred")
        row["certainty_label"] = ("画面确认" if certainty == "observed"
                                  else "模型推断")
        crop_id = fields.get("crop_id")
        available = bool(crop_id)
        if available:
            try:
                available = bool(evidence_lookup(crop_id))
            except Exception:
                available = False
        row["evidence_available"] = available
        row["evidence_url"] = ("/api/evidence/" + quote(crop_id, safe="")
                               if available else None)
        any_evidence = any_evidence or available
        wkey = fields.get("window_key") or []
        row["run_short"] = _short_code(wkey[1]) if len(wkey) == 4 else None
        row["config_short"] = _short_code(wkey[2]) if len(wkey) == 4 else None
        # C-139-R2 D1：is_current 恒为 bool——只认权威身份匹配，绝不
        # 用「最后一条记录」冒充当前（无权威身份 → 全部 False）。
        row["is_current"] = bool(
            cur_pair is not None and len(wkey) == 4
            and (str(wkey[1]), str(wkey[2])) == cur_pair)
        # C141：三序位证据段——仅当裁图服务已接线时附加（未接线保持既有
        # 形状）；未接线即 None → available=false；查询/读取异常在
        # _crop_evidence_slots 内结构化降级，绝不让理解面 500。
        if crop_service is not _CROP_SERVICE_NOT_WIRED:
            row["evidence"] = (
                _crop_evidence_slots(camera, row, crop_service)
                if crop_service is not None else
                {"available": False, "reason": "crop_service_unavailable"})
    # C-140 §3：融合版本历史分列行（先于顶层融合增强构建；二者同源 l4 原史）。
    fusion_history = _fusion_history_rows(l4_hist, cur_pair)
    fusion = summarized.get("fusion")
    if isinstance(fusion, dict):
        fusion = dict(fusion)
        items = []
        for item in (fusion.get("items") or []):
            if isinstance(item, dict):
                item = dict(item)
                if not isinstance(item.get("sources"), list):
                    item["sources"] = []
                items.append(item)
        fusion["items"] = items
        # D2：frame_refs 从 l4 原始记录回放（版本号精确匹配；缺失如实空）。
        # C-140 §3：同条记录回放窗口身份 → run/config 短码 + is_current
        #（与权威身份匹配才 True；记录无 window_key → False 不冒充当前）。
        version_id = fusion.get("version_id")
        fusion["frame_refs"] = []
        fusion["run_short"] = None
        fusion["config_short"] = None
        fusion["is_current"] = False
        if version_id is not None:
            for rec in reversed(l4_hist):
                if rec.get("version_id") is None:
                    continue
                if str(rec["version_id"]) == str(version_id):
                    fusion["frame_refs"] = _sanitize_frame_refs(
                        rec.get("frame_refs"))
                    coord = rec.get("coord_space")
                    if isinstance(coord, str) and coord:
                        fusion["coord_space"] = coord
                    wkey = rec.get("window_key")
                    if isinstance(wkey, list) and len(wkey) == 4:
                        fusion["run_short"] = _short_code(wkey[1])
                        fusion["config_short"] = _short_code(wkey[2])
                        fusion["is_current"] = bool(
                            cur_pair is not None
                            and (str(wkey[1]), str(wkey[2])) == cur_pair)
                    break
    return {"summary": summary, "branches": branches, "fusion": fusion,
            "fusion_history": fusion_history,
            "evidence_available": any_evidence,
            "current_identity": (dict(current_identity)
                                 if isinstance(current_identity, dict)
                                 else None)}


class WorkbenchDbUnavailable(RuntimeError):
    """工作台数据库不可用（文件缺失/目录不可写/迁移中）。

    单独一个异常类型，让接口层能区分「库暂时打不开」与「查询本身出错」，
    从而给出可识别的错误响应而不是空响应。
    只携带错误类型名，不带路径或凭据（脱敏）。
    """

class WorkbenchState:
    """工作台共享状态：结构化真值在 SQLite，证据文件只能按索引读取。"""

    def __init__(self, db_path, evidence_root=None, environment_provider=None,
                 config_path=None, legacy_db=None):
        self.db_path = db_path
        # 旧库路径（可选）：区域回退链的第二级。显式传入时优先于
        # 全局默认库；未传则 _zone_dbs() 退回产品默认值。
        self.legacy_db = legacy_db
        # 场所档案路径（可选）：设置后工作台可以读写理解配置，
        # 不必再启动一个独立的临时向导服务。
        self.config_path = config_path
        # 收敛事件库（可选）：只有显式接线时才提供新事件读取面；
        # 未接线时 convergence_events 返回 available=False，不冒充旧事件。
        self.convergence_db = None
        # 分级授权配置（可选）：未设置或未启用时按本机管理员处理，
        # 这样既有单用户部署不会因为新增权限层而打不开。
        self.access = {}
        self.evidence = EvidenceStore(
            evidence_root or os.path.join(
                os.path.dirname(os.path.abspath(db_path)), "evidence"))
        self.monitors = {}
        self.recorders = None      # RecordingManager（Z3，未启用时 None）
        # CameraRuntimeRegistry（值守接线后设置）；未接线时不伪造相机状态。
        self.runtime = None
        # 仅由接线方依据当前配置赋 bool；未接线时不猜测已关闭。
        self.understanding_enabled = None
        # 运行实例身份：每次构造唯一，供 R3 重启验收区分“同一份配置的不同进程
        # 实例”。只含随机标识与 UTC 启动时间——绝不含主机名、路径、PID 或凭据。
        self.runtime_instance_id = uuid.uuid4().hex
        self.started_at = datetime.now(timezone.utc).isoformat()
        # 默认本地优先。构造 provider 不会发起模型调用；只有管理员点击识别才会调用。
        self.environment_provider = (environment_provider
                                     if environment_provider is not None
                                     else build_provider({"channel": "local"}))
        self._lock = threading.Lock()
        # 相机热加载第二片：增删改不重启进程，改走「排队 + 守护应用线程 +
        # 状态可见」。_camera_ops_pending 待应用操作（FIFO）；_camera_op_status
        # 逐相机终态/进行态（camera_id → {op, status, error?}）；应用线程
        # 懒启（首次入队起）、daemon——进程退出自然带走，不设停止钩子。
        self._camera_ops_pending = collections.deque()
        self._camera_ops_lock = threading.Lock()
        self._camera_op_status = {}
        self._camera_op_worker = None

    def _conn(self):
        try:
            conn = sqlite3.connect(self.db_path)
        except sqlite3.Error as exc:
            # 库打不开是可预期的运行状态（文件缺失/目录不可写/迁移中）。
            # 必须变成可识别异常，否则 HTTP 线程直接崩成空响应。
            raise WorkbenchDbUnavailable(type(exc).__name__) from None
        conn.row_factory = sqlite3.Row
        return conn

    def cameras(self):
        """Prefer current runtime cameras, retaining historical rows for review."""
        try:
            conn = self._conn()
        except WorkbenchDbUnavailable as exc:
            # 记住错误状态，但**保持 cameras() 返回 list**：
            # 既有 5 处调用依赖它是列表。错误由 cameras_result() 暴露。
            self._cameras_error = str(exc)
            return []
        try:
            rows = conn.execute(
                "SELECT DISTINCT camera FROM zones").fetchall()
        except sqlite3.Error:
            # 旧库为空或未初始化时 zones 表不存在：历史相机为空即可，
            # 不能因此让整个相机列表接口失败（否则工作台无相机可选）。
            rows = []
        finally:
            conn.close()
        historical = [r[0] for r in rows]
        current = []
        runtime = getattr(self, "runtime", None)
        if runtime is not None:
            try:
                snapshot = runtime.snapshot()
                cameras = snapshot.get("cameras", []) if isinstance(snapshot, dict) else []
                if isinstance(cameras, list):
                    current = [row["camera"] for row in cameras
                               if isinstance(row, dict)
                               and isinstance(row.get("camera"), str)
                               and row["camera"]]
            except Exception:
                pass  # Unknown runtime identity does not remove historical data.
        # 第 41 轮：档案里的相机也算"已知"。
        # 此前只认库内 zones 行与 runtime 快照：刚配好、还没在工作台保存过
        # 区域的相机一律被当成"未知"，zone_config 返回 None，页面连网格都
        # 拿不到，更没法把区域保存进去。
        configured = []
        try:
            venue = self._venue_arg(None)
        except Exception:  # noqa: BLE001
            venue = {}
        for item in (venue.get("cameras") or []):
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                configured.append(item["id"])
        return [{"id": camera}
                for camera in dict.fromkeys(current + historical + configured)]

    def cameras_result(self):
        """带状态的相机列表；错误码脱敏（只回类型名，不回路径）。

        接口层用这个，避免把「库不可用」伪装成「没有相机」。
        """
        self._cameras_error = None
        items = self.cameras()
        if self._cameras_error:
            return {"ok": False,
                    "error": "db_unavailable",
                    "detail": self._cameras_error,
                    "cameras": []}
        return {"ok": True, "error": None,
                "cameras": items}

    # ---- 相机热加载第二片：排队 + 守护应用线程 + 状态可见 -----------------

    def camera_hotreload_available(self):
        """热加载可排队 → True。

        runtime 已接线且带 add_camera/remove_camera 原语 → True；
        runtime None 但带 runtime_bootstrap（相机热加载第三片：空态
        进程内 bootstrap kit）→ True（应用线程先 bootstrap 再增量）；
        其余 → False：处理器据此直接回 restart_required，**不入队**
        （不伪造排队）。
        """
        runtime = getattr(self, "runtime", None)
        if runtime is None:
            return callable(getattr(self, "runtime_bootstrap", None))
        return (callable(getattr(runtime, "add_camera", None))
                and callable(getattr(runtime, "remove_camera", None)))

    def camera_op_status_snapshot(self):
        """_camera_op_status 的浅拷贝快照（读侧无锁竞争；ui_api 投影用）。"""
        with self._camera_ops_lock:
            return {str(k): dict(v)
                    for k, v in self._camera_op_status.items()
                    if isinstance(v, dict)}

    def queue_camera_op(self, op, camera_id, camera=None):
        """入队一条相机操作并懒启应用线程（单守护线程，队列空即收）。

        op ∈ "add" | "remove" | "update"：update = remove+add 成对
        （应用线程内先摘后装，中态不外泄）。camera 是 add/update 用的
        **完整相机配置项**（调用方传入深拷贝，应用线程原样交
        runtime.add_camera）。同相机重复入队覆盖前一状态键（以最新
        操作为准）；状态先记 queued，应用线程逐条推进。
        """
        camera_id = str(camera_id or "")
        if not camera_id or op not in ("add", "remove", "update"):
            return False
        with self._camera_ops_lock:
            self._camera_ops_pending.append({
                "op": op,
                "camera_id": camera_id,
                "camera": dict(camera) if isinstance(camera, dict) else None,
            })
            self._camera_op_status[camera_id] = {"op": op, "status": "queued"}
            if self._camera_op_worker is None:
                worker = threading.Thread(
                    target=self._camera_ops_worker_loop,
                    name="camera-hotreload", daemon=True)
                self._camera_op_worker = worker
                worker.start()
        return True

    def _camera_ops_worker_loop(self):
        """守护应用线程主循环：逐条取队首应用；队列空则收线。

        懒启合同：与 queue_camera_op 同锁判定——收线前在锁内置空
        _camera_op_worker 并复检队列，入队方在锁内看到 None 才起新线程，
        任何时刻至多一条应用线程，且不会有队首无人认领的窗口。
        """
        while True:
            with self._camera_ops_lock:
                if not self._camera_ops_pending:
                    self._camera_op_worker = None
                    return
                entry = self._camera_ops_pending.popleft()
            try:
                self._apply_camera_entry(entry)
            except Exception:  # noqa: BLE001
                # 全捕获不外溢：应用线程的异常绝不穿透到线程外
                #（线程崩了后续队列就没人应用了）；单条失败已如实记态。
                pass

    def _camera_op_mark(self, camera_id, status, error=None):
        """写逐相机操作状态；error 缺席时摘键（不残留旧错误）。"""
        with self._camera_ops_lock:
            record = self._camera_op_status.setdefault(
                str(camera_id), {"op": "add"})
            record["status"] = status
            if error:
                record["error"] = str(error)
            else:
                record.pop("error", None)

    def _apply_camera_entry(self, entry):
        """应用单条操作：逐条调 runtime.add_camera / remove_camera。

        终态合同：成功 → active；失败 → failed + 失败原码（runtime
        返回的 error 原样透出，绝不造「已生效」）；runtime 缺席或缺
        原语 → restart_required（如实：这条只能重启后生效）。remove
        的 camera_not_found 只在 update 的 remove+add 对里容忍——
        运行时本就没有它，直接装配即可；单发 remove 找不到 id 仍算
        failed（对删除来说运行时没有它意味着状态漂移，如实报）。
        """
        camera_id = str(entry.get("camera_id") or "")
        op = entry.get("op") or "add"
        with self._camera_ops_lock:
            record = self._camera_op_status.setdefault(camera_id, {"op": op})
            record["status"] = "applying"
            record.pop("error", None)
        # 相机热加载第三片：空态（runtime None）先走进程内 bootstrap——
        # 首台启用相机触发一次性全量装配（工作记录 10:1x 设计）；成功后
        # state.runtime 已接，op 相机若已随档案装配则直接 active（全量
        # 装配使其冗余），否则继续走增量 add_camera。bootstrap 异常如实
        # 记 failed + 原码（state.runtime 保持 None，下次 op 可重试）；
        # bootstrap 缺席（旧调用方/测试桩）→ 维持第二片 restart_required。
        runtime = getattr(self, "runtime", None)
        if runtime is None:
            bootstrap = getattr(self, "runtime_bootstrap", None)
            if not callable(bootstrap):
                self._camera_op_mark(camera_id, "restart_required")
                return
            try:
                bootstrap()
            except Exception as exc:
                self._camera_op_mark(camera_id, "failed", str(exc))
                return
            runtime = getattr(self, "runtime", None)
            if runtime is None:
                self._camera_op_mark(camera_id, "restart_required")
                return
        add = getattr(runtime, "add_camera", None) if runtime else None
        remove = getattr(runtime, "remove_camera", None) if runtime else None
        if not callable(add) or not callable(remove):
            self._camera_op_mark(camera_id, "restart_required")
            return
        if op == "add":
            # 全量装配已含该相机（bootstrap 按 venue 装配了全部启用相机）
            cams = getattr(runtime, "cameras", None)
            members = [
                str(c.get("id")) for c in (cams or [])
                if isinstance(c, dict) and c.get("id") is not None
            ]
            if camera_id in members:
                self._camera_op_mark(camera_id, "active")
                return
        try:
            if op == "add":
                self._camera_op_finish(
                    camera_id, runtime.add_camera(entry.get("camera") or {}))
                return
            if op == "remove":
                self._camera_op_finish(
                    camera_id, runtime.remove_camera(camera_id))
                return
            # update = remove + add 成对：remove 的 camera_not_found 容忍。
            removed = runtime.remove_camera(camera_id)
            if not (isinstance(removed, dict) and removed.get("ok") is True) \
                    and not (isinstance(removed, dict)
                             and removed.get("error") == "camera_not_found"):
                self._camera_op_finish(camera_id, removed)
                return
            self._camera_op_finish(
                camera_id, runtime.add_camera(entry.get("camera") or {}))
        except Exception as exc:  # noqa: BLE001
            # 原语本身不该抛（第一片合同在返回值里报原码）；万一抛了，
            # 如实记 failed + 异常类名，状态不悬在 applying。
            self._camera_op_mark(camera_id, "failed",
                                 error=type(exc).__name__)

    def _camera_op_finish(self, camera_id, result):
        """按 runtime 原语返回值定终态；异常类名也按原码口径透出。"""
        if isinstance(result, dict) and result.get("ok") is True:
            self._camera_op_mark(camera_id, "active")
        else:
            error = (result.get("error")
                     if isinstance(result, dict) else None)
            self._camera_op_mark(camera_id, "failed", error=error)

    def zones(self, camera_id):
        """从 SQLite zones 表读取指定相机的区域配置。"""
        conn = self._conn()
        row = conn.execute(
            "SELECT data FROM zones WHERE camera = ?", (camera_id,)).fetchone()
        conn.close()
        return json.loads(row["data"]) if row else []

    def environment_status(self, camera_id):
        """环境档案与通道状态；读取不调用模型，也不返回任何本地路径或凭据。"""
        if not CAMERA_ID_RE.match(camera_id or ""):
            return None
        if camera_id not in self.monitors and not any(
                camera["id"] == camera_id for camera in self.cameras()):
            return None
        conn = self._conn()
        try:
            profile = EnvironmentStore(conn).load(camera_id)
        finally:
            conn.close()
        channel = getattr(self.environment_provider, "name", None)
        return {"camera": camera_id, "profile": profile,
                "state": "ready" if profile else "required",
                "channel": channel if channel in ("local", "cloud") else None}

    def analyze_environment(self, camera_id, *, cloud_confirmed=False):
        """用当前帧执行一次管理员触发识别；建议绝不写入 zones。"""
        status = self.environment_status(camera_id)
        if status is None:
            return "unknown", None
        monitor = self.monitors.get(camera_id)
        frame = getattr(monitor, "latest_frame_bgr", None)
        if frame is None:
            return "unavailable", None
        try:
            frame = frame.copy()
        except (AttributeError, TypeError, ValueError):
            return "unavailable", None
        conn = self._conn()
        try:
            return EnvironmentStore(conn).analyze(
                camera_id, provider=self.environment_provider,
                frame_bgr=frame, cloud_confirmed=cloud_confirmed)
        finally:
            conn.close()

    def _camera_grid(self, camera_id):
        """目标相机的实际网格：monitor → 场所档案 → 默认。

        第 41 轮：此前 zone_config/save_zones 在 monitor 不在时直接用
        Grid()（18×22），而检测器用相机档案的 grid（例如 12×16）。
        结果是同一份区域配置在两边索引不同：页面显示的格子和检测器
        实际命中的位置对不上，越界索引还被当成合法。
        """
        monitor = self.monitors.get(camera_id)
        if monitor is not None:
            grid = getattr(monitor, "grid", None)
            if grid is not None:
                return grid
        try:
            venue = self._venue_arg(None)
        except Exception:  # noqa: BLE001
            venue = {}
        for camera in (venue.get("cameras") or []):
            if not isinstance(camera, dict):
                continue
            if camera.get("id") != camera_id:
                continue
            spec = camera.get("grid")
            if isinstance(spec, dict):
                try:
                    return Grid(rows=int(spec.get("rows") or DEFAULT_ROWS),
                                cols=int(spec.get("cols") or DEFAULT_COLS))
                except (TypeError, ValueError):
                    break
            break
        return Grid()


    def _camera_archive_zones(self, camera_id):
        """场所档案里该相机的区域（最后一级回退）。"""
        try:
            venue = self._venue_arg(None)
        except Exception:  # noqa: BLE001
            return []
        for camera in (venue.get("cameras") or []):
            if isinstance(camera, dict) and camera.get("id") == camera_id:
                zones = camera.get("zones")
                return list(zones) if isinstance(zones, list) else []
        return []

    def _zone_dbs(self):
        """参与逐相机回退的库，按优先级排列。

        本次实例库（db_path / convergence_db）在前，旧库在后。
        """
        dbs = []
        for attr in ("db_path", "convergence_db"):
            path = getattr(self, attr, None)
            if path and path not in dbs:
                dbs.append(path)
        # 第 43 轮：旧库只能由入口显式传入。此前这里 try 导入
        # 产品目录对象——那个名字只在装配主链的函数内导入，
        # 模块并不导出。ImportError 被静默吞掉，工作台于是永远跳过旧库，
        # 升级期编辑器和检测器看到不同区域。
        # 现在只认构造参数，不做猜路径：猜错比不猜更危险。
        legacy = getattr(self, "legacy_db", None)
        if legacy and legacy not in dbs:
            dbs.append(legacy)
        return dbs

    def zone_config(self, camera_id):
        """返回圈选真值及运行时应用状态；未知相机不伪造空配置。

        第 42 轮：回显必须与启动恢复**同一顺序**——本次实例库 → 旧库 →
        场所档案。此前这里只查本次实例库，无行就返回空列表，而检测器按
        恢复出的档案/旧库区域运行：操作员看不到正在生效的区域，此时新增
        一个区域并保存，页面提交整份列表，原有区域及其规则就被覆盖掉了。
        """
        if not CAMERA_ID_RE.match(camera_id or ""):
            return None
        known = [item.get("id") for item in self.cameras()
                 if isinstance(item, dict)]
        if camera_id not in known:
            return None
        monitor = self.monitors.get(camera_id)
        grid = self._camera_grid(camera_id)
        zones, source = resolve_zone_set(
            camera_id, self._zone_dbs(), self._camera_archive_zones(camera_id))
        return {
            "camera": camera_id,
            "grid": {"rows": grid.rows, "cols": grid.cols},
            "zones": zones,
            "zone_source": source,
            "runtime": ("active" if monitor is not None
                        else "restart_required"),
            "revision": (monitor.zone_revision
                         if monitor is not None else None),
            "pending": (monitor._pending_zones is not None
                        if monitor is not None else False),
        }

    # ---- 环境基线（工作包 A：值守前置 + 版本化可追溯） ----

    def _record_baseline_failure(self, camera_id, summary):
        from .db import record_environment_baseline_failure
        conn = self._conn()
        try:
            record_environment_baseline_failure(conn, camera_id,
                                                summary=summary)
        finally:
            conn.close()

    def environment_baseline(self, camera_id):
        """当前相机基线状态（零模型调用、零路径外泄）。

        "已存过版本"与"当前可进入正常值守"分开：当前版本原始画面缺失/损坏/
        哈希不符时返回 evidence_broken（需修复或复核），绝不按 ready 解锁。
        历史版本行永不因证据丢失被删除或改写。旧 meta env: 文本档案不算基线。
        """
        if not CAMERA_ID_RE.match(camera_id or ""):
            return None
        from .db import environment_baseline_status
        conn = self._conn()
        try:
            status = environment_baseline_status(conn, camera_id)
        finally:
            conn.close()
        legacy = self._legacy_environment_profile(camera_id)
        status["legacy_profile"] = bool(legacy)
        status["evidence_available"] = False
        if status.get("state") == "baseline_required" and legacy:
            status["reason"] = "legacy_profile_without_evidence"
        if status.get("state") == "ready":
            try:
                self.evidence.read_scene_frame(
                    status["evidence_path"],
                    sha256=status.get("evidence_sha256"),
                    size_bytes=status.get("evidence_size"))
                status["evidence_available"] = True
            except (ValueError, TypeError):
                # 当前版本证据失效：版本行与历史照旧保留，但不得解锁值守
                status["state"] = "evidence_broken"
                status["evidence_available"] = False
                status["reason"] = "evidence_missing_or_corrupt"
        if status.get("model_id") == "unknown":
            status["comparison_insufficient"] = True
        status.pop("evidence_path", None)   # 本机路径绝不下发
        status.pop("evidence_sha256", None)
        status.pop("evidence_size", None)
        return status

    def _legacy_environment_profile(self, camera_id):
        if not CAMERA_ID_RE.match(camera_id or ""):
            return None
        conn = self._conn()
        try:
            return EnvironmentStore(conn).load(camera_id)
        finally:
            conn.close()

    def environment_baseline_history_v2(self, camera_id, limit=20):
        """版本历史：每版逐次完整性复核可回看性，旧版与当前版可辨识。

        evidence_available 为该版本自己的原始画面（绝不拿当前帧冒充旧帧）；
        模型/配置标识缺失时如实 unknown 并标注比较条件不足。
        """
        from .db import environment_baseline_history
        if not CAMERA_ID_RE.match(camera_id or ""):
            return None
        conn = self._conn()
        try:
            rows = environment_baseline_history(conn, camera_id, limit=limit)
        finally:
            conn.close()
        from .db import get_environment_baseline
        conn = self._conn()
        try:
            for row in rows:
                full = get_environment_baseline(conn, row["baseline_id"])
                available = False
                if full is not None and full.get("evidence_path"):
                    try:
                        self.evidence.read_scene_frame(
                            full["evidence_path"],
                            sha256=full.get("evidence_sha256"),
                            size_bytes=full.get("evidence_size"))
                        available = True
                    except (ValueError, TypeError):
                        available = False
                row["evidence_available"] = available
                row["is_current"] = (row.get("status") == "valid")
                if row.get("model_id") == "unknown":
                    row["comparison_insufficient"] = True
        finally:
            conn.close()
        return rows

    def _discard_attempt_file(self, stored):
        """失败清理双证（A-R2）：本次尝试令牌 + 库内零引用才可删。

        不能仅凭"计算出的文件名等于本次路径"认定所有权；引用核验不可用时
        保守不删（宁可留待人工，绝不误删旧版本证据）。
        """
        try:
            check = self._conn()
            try:
                row = check.execute(
                    "SELECT COUNT(*) AS n FROM environment_baselines"
                    " WHERE evidence_path=?", (stored["path"],)).fetchone()
                referenced = int(row["n"])
            finally:
                check.close()
        except Exception:
            referenced = 1   # 无法核验引用 → 保守不删
        if referenced > 0:
            return
        try:
            self.evidence.discard_attempt_file(
                stored["path"], stored.get("owner_token"))
        except (ValueError, OSError):
            pass

    def read_baseline_frame(self, camera_id, baseline_id=None):
        """按受控版本身份读取该版本自己的原始画面；返回 (state, bytes|None)。

        每次读取逐字节校验大小与完整 SHA-256；不存在/损坏 → 明确不可回看，
        绝不以当前帧替代旧帧；不接受任何客户端文件路径。
        """
        from .db import get_environment_baseline, environment_baseline_status
        if baseline_id is not None and ("/" in baseline_id or "\\"
                                        in baseline_id or not baseline_id):
            return "unknown", None
        conn = self._conn()
        try:
            if baseline_id is None:
                status = environment_baseline_status(conn, camera_id)
                row = ({"evidence_path": status.get("evidence_path"),
                        "evidence_sha256": status.get("evidence_sha256"),
                        "evidence_size": status.get("evidence_size"),
                        "camera": camera_id}
                       if status.get("state") in ("ready", "evidence_broken")
                       else None)
            else:
                row = get_environment_baseline(conn, baseline_id)
                if row is not None and row.get("camera") != camera_id:
                    row = None
        finally:
            conn.close()
        if row is None or not row.get("evidence_path"):
            return "unavailable", None
        try:
            content = self.evidence.read_scene_frame(
                row["evidence_path"],
                sha256=row.get("evidence_sha256"),
                size_bytes=row.get("evidence_size"))
        except (ValueError, TypeError):
            return "corrupt", None
        return "available", content

    def _baseline_frame(self, camera_id):
        """取建立基线用的当前画面。

        两级来源：
        1. 工作台的 monitors（原生值守监视器）；
        2. 收敛运行时的 latest_frame（收敛链自己的相机线程）。

        为什么需要第二级：收敛链运行时 monitors 从未被填充，
        只查 monitors 会永远返回"当前相机尚无可用画面"，
        基线因此建不起来、门控永不生效（已实测复现）。
        """
        monitor = self.monitors.get(camera_id)
        frame = getattr(monitor, "latest_frame_bgr", None)
        if frame is not None:
            return frame
        runtime = getattr(self, "runtime", None)
        getter = getattr(runtime, "latest_frame", None)
        if callable(getter):
            try:
                return getter(camera_id)
            except Exception:  # noqa: BLE001
                return None
        return None

    def establish_environment_baseline(self, camera_id, *, mode="first-use",
                                       cloud_confirmed=False):
        """建立/复核环境基线：采集全屏帧 → 受控落盘 → 识别 → 版本化落库。

        返回 (state, payload)。state: ok | unknown | busy |
        frame_unavailable | confirmation_required | unavailable | invalid |
        conflict。失败只记固定中文摘要，不触碰既有有效版本；云端必须逐次
        确认（在任何外发之前拒绝）。
        """
        if not CAMERA_ID_RE.match(camera_id or ""):
            return "unknown", None
        if camera_id not in self.monitors and not any(
                camera["id"] == camera_id for camera in self.cameras()):
            return "unknown", None
        with self._lock:
            building = getattr(self, "_baseline_building", None)
            if building is None:
                building = set()
                self._baseline_building = building
            if camera_id in building:
                return "busy", None
            building.add(camera_id)
        try:
            frame = self._baseline_frame(camera_id)
            if frame is None:
                self._record_baseline_failure(camera_id, "当前相机尚无可用画面")
                return "frame_unavailable", None
            try:
                frame = frame.copy()
            except (AttributeError, TypeError, ValueError):
                self._record_baseline_failure(camera_id, "当前相机尚无可用画面")
                return "frame_unavailable", None
            conn = self._conn()
            try:
                env_state, profile = EnvironmentStore(conn).analyze(
                    camera_id, provider=self.environment_provider,
                    frame_bgr=frame, cloud_confirmed=cloud_confirmed)
            finally:
                conn.close()
            if env_state != "ok" or not isinstance(profile, dict):
                reason = {"confirmation_required": "云端识别需要逐次确认",
                          "invalid": "识别结果不完整，请重试",
                          "unavailable": "识别服务暂不可用"}.get(
                              env_state, "识别失败")
                self._record_baseline_failure(camera_id, reason)
                return env_state, None
            # 原始画面：用与识别完全相同的参数重编码，哈希对齐 profile
            import cv2
            try:
                ok, encoded = cv2.imencode(
                    ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
            except (cv2.error, TypeError, ValueError):
                ok = False
            if not ok:
                self._record_baseline_failure(camera_id, "画面编码失败")
                return "unavailable", None
            jpeg = encoded.tobytes()
            expected = profile.get("frame_sha256")
            if expected and hashlib.sha256(jpeg).hexdigest() != expected:
                # 画面与识别对象不一致：绝不把对不上号的证据写成基线
                self._record_baseline_failure(camera_id, "画面与识别结果不一致")
                return "unavailable", None
            stored = self.evidence.save_scene_frame(
                camera=camera_id, frame_bytes=jpeg,
                established_at=time.time())
            from .db import establish_environment_baseline
            summary_parts = [str(profile.get("scene_type") or ""),
                             str(profile.get("lighting") or ""),
                             str(profile.get("risk_notes") or "")]
            # 真实可辨认的模型标识与配置指纹；拿不到就写 unknown 并标注
            # "比较条件不足"，绝不用 channel 名或网格尺寸冒充身份。
            model_id = str(getattr(self.environment_provider, "model", "")
                           or "unknown")
            provider_base = getattr(self.environment_provider, "base", None)
            try:
                from .environment import build_prompt
                fingerprint_src = json.dumps(
                    {"model": model_id,
                     "base": str(provider_base) if provider_base else None,
                     "prompt": build_prompt()},
                    sort_keys=True, ensure_ascii=False)
                fingerprint = hashlib.sha256(
                    fingerprint_src.encode("utf-8")).hexdigest()[:16]
            except Exception:
                fingerprint = "unknown"
            if model_id == "unknown" or fingerprint == "unknown":
                fingerprint = "unknown"


            db_conn = self._conn()
            try:
                version = establish_environment_baseline(
                    db_conn,
                    camera=camera_id,
                    baseline_id="baseline:" + camera_id + ":"
                                + uuid.uuid4().hex[:12],
                    established_at=time.time(),
                    established_via=("review" if mode == "review"
                                     else "first-use"),
                    scene_summary=" · ".join(
                        part for part in summary_parts if part),
                    machine_state=str(profile.get("machine_state")
                                      or "unknown"),
                    profile=profile,
                    model_id=model_id,
                    config_fingerprint=fingerprint,
                    evidence_path=stored["path"],
                    evidence_sha256=stored["sha256"],
                    evidence_size=stored["size_bytes"],
                    payload={"frame_sha256": expected,
                             "provider_analyzed_at": profile.get(
                                 "analyzed_at"),
                             "comparison_insufficient": (
                                 model_id == "unknown")})
            except Exception:
                db_conn.close()
                self._discard_attempt_file(stored)
                self._record_baseline_failure(camera_id, "基线写入失败")
                return "unavailable", None
            db_conn.close()
            if version is None:
                # 指针竞争：本次新写文件同样清理，绝不留孤立资产
                self._discard_attempt_file(stored)
                return "conflict", None
            return "ok", {"camera": camera_id, "version": version,
                          "profile": profile,
                          "model_id": model_id,
                          "config_fingerprint": fingerprint,
                          "comparison_insufficient": (
                              model_id == "unknown")}
        finally:
            with self._lock:
                building = getattr(self, "_baseline_building", set())
                building.discard(camera_id)

    def read_recording(self, asset_id):
        """录像读取契约：只认库内索引，绝不按请求路径裸读。

        片段以 kind="clip" 证据存在新事件库里，走受控证据读取（含哈希
        校验与根目录围栏）。分段录像本身走 /api/convergence/recording/。
        """
        state, content = self.read_convergence_evidence(asset_id)
        if content is None:
            return ("unknown" if state == "ok" else state), None
        return "ok", content

    def read_frame(self, camera_id, max_width=1280, quality=85):
        """按需编码在线相机最新帧；不把工作台预览成本放进逐帧快路径。"""
        if not CAMERA_ID_RE.match(camera_id or ""):
            return "unknown", None
        monitor = self.monitors.get(camera_id)
        frame = None
        if monitor is not None:
            frame = monitor.latest_frame_bgr
        if frame is None:
            # 收敛运行时没有旧 Monitor：从它的帧环取最新帧，
            # 否则工作台会永远 404（前端表现为无画面）。
            runtime = getattr(self, "runtime", None)
            getter = getattr(runtime, "latest_frame", None)
            if callable(getter):
                try:
                    frame = getter(camera_id)
                except Exception:  # noqa: BLE001
                    frame = None
        if frame is None:
            return ("offline", None) if monitor is None else ("empty", None)
        try:
            import cv2
            height, width = frame.shape[:2]
            if width > max_width:
                target_height = max(1, round(height * max_width / width))
                frame = cv2.resize(frame, (max_width, target_height),
                                   interpolation=cv2.INTER_AREA)
            ok, encoded = cv2.imencode(
                ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
            if not ok:
                return "encode_failed", None
            return "available", encoded.tobytes()
        except (AttributeError, TypeError, ValueError, OSError):
            return "encode_failed", None

    def save_zones(self, camera_id, zones, *, expected_revision=None):
        """保存区域配置到 SQLite zones 表（JSON 序列化存储）。

        camera_id 必须过白名单（防注入/防脏键）；不合法抛 ValueError。

        第 42 轮：编辑器拿到的是「当前生效的区域」（可能来自旧库或场所档案），
        保存时提交它的完整列表。这里刻意**保存整份列表**——用户看到什么就存
        什么，包括删掉其中某几条。防止误覆盖靠的是回显正确（见 zone_config），
        而不是在保存时偷偷合并看不到的内容。

        expected_revision：可选乐观锁。编辑器打开时若带了 revision，而运行时
        此间已被别的会话改过，拒绝写入，避免后写覆盖前写。
        """
        if not CAMERA_ID_RE.match(camera_id or ""):
            raise ValueError(f"非法 camera_id: {camera_id!r}")
        monitor = self.monitors.get(camera_id)
        grid = self._camera_grid(camera_id)
        if expected_revision is not None and monitor is not None:
            if (monitor.zone_revision is not None
                    and monitor.zone_revision != expected_revision):
                raise ValueError("区域已被其他会话修改，请重新打开编辑器")
        zones = normalize_zones(zones, grid)
        conn = self._conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO zones (camera, data) VALUES (?,?)",
                (camera_id, json.dumps(zones, ensure_ascii=False)))
            conn.commit()
        except sqlite3.Error as exc:
            # 第 44 轮：写入失败必须回滚并关连接，再把底层错误变成可识别
            # 类型。此前失败时连接既没 rollback 也没 close，事务悬挂、
            # 文件句柄泄漏，HTTP 线程还会把原始 sqlite 异常抛成 500。
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise WorkbenchDbUnavailable(
                "save_zones:%s" % (type(exc).__name__,)) from None
        finally:
            conn.close()
        revision = monitor.request_zone_update(zones) if monitor is not None \
            else None
        return {"runtime": "queued" if monitor is not None
                else "restart_required", "revision": revision,
                "zones": zones}

    @staticmethod
    def _decode_json_fields(item, fields):
        for field, fallback in fields:
            try:
                item[field] = json.loads(item.get(field) or "null")
            except (TypeError, ValueError):
                item[field] = fallback
            if item[field] is None:
                item[field] = fallback
        return item

    @staticmethod
    def _user_feedback_rows(conn, event_id, owner_kind="semantic"):
        try:
            from .feedback import get_feedback
            rows = (get_feedback(conn, event_id, owner_kind="fact")
                    if owner_kind == "fact" else get_feedback(conn, event_id))
            return rows
        except Exception:
            return None  # Unavailable is not a false claim of empty history.

    @staticmethod
    def _user_feedback_current(conn, event_id, owner_kind="semantic"):
        try:
            from .feedback import get_feedback_summary
            return get_feedback_summary(conn, event_id, owner_kind=owner_kind)
        except Exception:
            return None

    @staticmethod
    def _user_feedback_supported(owner_kind="semantic"):
        try:
            import inspect
            from .feedback import record_feedback
            return callable(record_feedback) and (owner_kind != "fact" or
                "owner_kind" in inspect.signature(record_feedback).parameters)
        except Exception:
            return False

    def record_user_feedback(self, event_id, *, display_name=None,
                             misreport=None, request_id=None,
                             owner_kind="semantic"):
        from .feedback import record_feedback
        conn = self._conn()
        outer_transaction = conn.in_transaction
        try:
            kwargs = {"display_name": display_name, "misreport": misreport,
                      "request_id": request_id}
            if owner_kind == "fact":
                kwargs["owner_kind"] = "fact"
            result = record_feedback(conn, event_id, **kwargs)
            if result.get("status") in ("recorded", "idempotent") and not outer_transaction:
                conn.commit()
            return result
        except Exception:
            if not outer_transaction:
                conn.rollback()
            return {"status": "feedback_unavailable"}
        finally:
            if not outer_transaction:
                conn.close()

    def event_detail(self, event_id):
        """返回三层事实及证据元数据，不暴露本地文件路径。"""
        conn = self._conn()
        try:
            event_row = conn.execute(
                "SELECT * FROM semantic_events WHERE semantic_event_id=?",
                (event_id,)).fetchone()
            if event_row is None:
                return None
            event = self._decode_json_fields(
                dict(event_row), (("payload", {}),))
            event.pop("best_frame_path", None)
            review_row = conn.execute(
                "SELECT * FROM review_segments WHERE review_id=?",
                (event["review_id"],)).fetchone()
            object_row = conn.execute(
                "SELECT * FROM tracked_objects WHERE object_id=?",
                (event["object_id"],)).fetchone()
            assets = conn.execute(
                "SELECT asset_id,owner_type,owner_id,camera,kind,state,mime,"
                " t_start,t_end,score,size_bytes,sha256,created_at,updated_at,"
                " metadata FROM evidence_assets"
                " WHERE owner_type='semantic_event' AND owner_id=?"
                " ORDER BY created_at",
                (event_id,)).fetchall()
            user_feedback = self._user_feedback_rows(conn, event_id)
            user_feedback_current = self._user_feedback_current(conn, event_id)
        finally:
            conn.close()

        review = None
        if review_row is not None:
            review = self._decode_json_fields(
                dict(review_row), (("object_ids", []),
                                   ("semantic_event_ids", []),
                                   ("payload", {})))
        tracked_object = None
        if object_row is not None:
            tracked_object = self._decode_json_fields(
                dict(object_row), (("payload", {}),))
            tracked_object.pop("best_frame_path", None)
        evidence = []
        for row in assets:
            item = self._decode_json_fields(dict(row), (("metadata", {}),))
            if item["kind"] == "clean_best_frame" and \
                    item["mime"] == "image/jpeg":
                item["content_url"] = "/api/evidence/" + quote(
                    item["asset_id"], safe="")
            evidence.append(item)
        return {"event": event, "review": review,
                "object": tracked_object, "evidence": evidence,
                "user_feedback": user_feedback,
                "user_feedback_current": user_feedback_current,
                "user_feedback_write_supported": self._user_feedback_supported()}

    def read_evidence(self, asset_id):
        """从索引安全读取 JPEG；返回 (state, bytes|None)。"""
        conn = self._conn()
        row = conn.execute(
            "SELECT path,kind,mime,size_bytes,sha256 FROM evidence_assets"
            " WHERE asset_id=?", (asset_id,)).fetchone()
        if row is None:
            conn.close()
            return "unknown", None

        def mark(state):
            conn.execute(
                "UPDATE evidence_assets SET state=?,updated_at=?"
                " WHERE asset_id=?", (state, time.time(), asset_id))
            conn.commit()

        if row["kind"] != "clean_best_frame" or row["mime"] != "image/jpeg":
            conn.close()
            return "unsupported", None
        try:
            full_path = self.evidence.resolve(row["path"])
        except (TypeError, ValueError, OSError):
            mark("corrupt")
            conn.close()
            return "corrupt", None
        try:
            with open(full_path, "rb") as handle:
                content = handle.read()
        except FileNotFoundError:
            mark("missing")
            conn.close()
            return "missing", None
        except OSError:
            mark("corrupt")
            conn.close()
            return "corrupt", None

        valid = content.startswith(b"\xff\xd8") and content.endswith(b"\xff\xd9")
        if row["size_bytes"] is not None:
            valid = valid and len(content) == int(row["size_bytes"])
        if row["sha256"]:
            valid = valid and hashlib.sha256(content).hexdigest() == row["sha256"]
        if not valid:
            mark("corrupt")
            conn.close()
            return "corrupt", None
        mark("available")
        conn.close()
        return "available", content

    def evidence_available(self, asset_id):
        """受控证据键当前能否经 /api/evidence 取到（C-139 §5 D3 诚实判定）。

        只查 evidence_assets 索引中 read_evidence 受理的 JPEG 证据
        （kind=clean_best_frame 且 mime=image/jpeg）并确认文件仍在证据根
        内——只 stat，不读图像、不改状态。理解链的内存裁图未持久化时
        索引无行 → False：页面必须显示「原始裁图尚未保存」，绝不给
        失效链接。
        """
        key = str(asset_id or "")
        if not key or "/" in key:
            return False
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT kind,mime,path FROM evidence_assets"
                " WHERE asset_id=?", (key,)).fetchone()
            if row is None or row["kind"] != "clean_best_frame" \
                    or row["mime"] != "image/jpeg":
                return False
            try:
                full_path = self.evidence.resolve(row["path"])
            except (TypeError, ValueError, OSError):
                return False
            return os.path.isfile(full_path)
        finally:
            conn.close()

    # ---- 收敛事件库（新主链只读查询；旧 /api/events 语义保持不变） ----

    def read_convergence_evidence(self, evidence_id):
        """从新事件库读取证据帧；只允许受控相对路径与哈希校验。"""
        from .event_store import EventStore
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return "unknown", None
        store = EventStore(path)
        try:
            row = store.conn.execute(
                "SELECT path, sha256, state FROM evidence WHERE evidence_id=?",
                (evidence_id,)).fetchone()
            if row is None:
                return "unknown", None
            if row["state"] != "available":
                return row["state"], None
            base = os.path.dirname(os.path.abspath(path))
            full = os.path.abspath(os.path.join(base, row["path"]))
            if not full.startswith(base + os.sep):
                return "corrupt", None
            with open(full, "rb") as handle:
                content = handle.read()
            if hashlib.sha256(content).hexdigest() != row["sha256"]:
                return "corrupt", None
            return "ok", content
        except FileNotFoundError:
            return "missing", None
        except (OSError, TypeError, ValueError):
            return "corrupt", None
        finally:
            store.close()

    def _venue_arg(self, venue):
        """接受 None / 字典 / 配置文件路径，统一返回字典。"""
        if venue is None:
            # state 侧没有 _venue_for_models（那是 handler 的方法），
            # 这里直接按 config_path 读；读不到按空字典（= 旧配置口径）。
            path = getattr(self, "config_path", None)
            if not path or not os.path.isfile(str(path)):
                return {}
            try:
                with open(str(path), encoding="utf-8-sig") as fh:
                    loaded = json.load(fh)
                return loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                return {}
        if isinstance(venue, dict):
            return venue
        try:
            with open(str(venue), encoding="utf-8-sig") as fh:
                loaded = json.load(fh)
            return loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            return {}
    def _notify_ack_enabled(self, venue=None):
        """人工确认之「告警/通知确认」是否启用（第 35 轮插件化）。

        语义：工作台**读取**通知时是否把它从 generated 置为 available。
        区分「已启用」与「未配置」是必须的：
          - 新配置（policy_defaults == "generic"）：默认**关闭**；
          - 旧配置（无标记）                ：保持原行为（开启），不静默改语义；
          - 显式 l3.confirmation.notify_ack_enabled：两种配置都按它来。
        """
        venue = self._venue_arg(venue)
        l3_cfg = (venue or {}).get("l3") or {}
        confirmation = {}
        if isinstance(l3_cfg, dict):
            confirmation = l3_cfg.get("confirmation") or {}
        explicit = (confirmation.get("notify_ack_enabled")
                    if isinstance(confirmation, dict) else None)
        if isinstance(explicit, bool):
            return explicit
        # 新配置默认关闭；旧配置（无标记）保持开启。
        return (venue or {}).get("policy_defaults") != "generic"

    def _cache_reuse_enabled(self, venue=None):
        """缓存复用资格开关（第 35 轮插件化）。

        只是「要不要尝试复用」的开关；即使开启，can_reuse() 仍要求
        有条目 + fact_signature + 指纹一致——未确认时不会被误复用。
        """
        venue = self._venue_arg(venue)
        l3_cfg = (venue or {}).get("l3") or {}
        confirmation = {}
        if isinstance(l3_cfg, dict):
            confirmation = l3_cfg.get("confirmation") or {}
        explicit = (confirmation.get("cache_reuse_enabled")
                    if isinstance(confirmation, dict) else None)
        if isinstance(explicit, bool):
            return explicit
        return (venue or {}).get("policy_defaults") != "generic"
    def convergence_events(self, camera=None, state=None, limit=50):
        """从新事件库读取统一事件列表；库不存在返回空，不冒充旧事件。"""
        from .event_store import EventStore
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return {"events": [], "source": "convergence", "available": False}
        store = EventStore(path)
        try:
            sql = ("SELECT e.event_id, e.camera_id, e.t_start, e.t_last,"
                   " e.t_end, e.end_reason, e.state, e.observation_count,"
                   " e.kinds_seen, e.object_refs,"
                   " (SELECT text FROM notifications n WHERE n.event_id="
                   "  e.event_id AND n.kind='initial_fact' LIMIT 1)"
                   "  AS initial_text,"
                   " (SELECT COUNT(*) FROM description_versions d"
                   "  WHERE d.event_id=e.event_id) AS description_count,"
                   " (SELECT a.outcome FROM understanding_attempts a"
                   "  WHERE a.event_id=e.event_id"
                   "  ORDER BY a.t_attempt DESC, a.attempt_id DESC"
                   "  LIMIT 1) AS understanding_outcome,"
                   # 最新一版描述的结构化字段（人数/姿态/关系）：
                   # 没有它就只是一句话，用户没法按"躺着的人"去筛。
                   " (SELECT payload FROM description_versions d"
                   "  WHERE d.event_id=e.event_id"
                   "  ORDER BY d.version DESC LIMIT 1) AS latest_payload,"
                   # 录像位置：有引用时列表直接给播放入口（首个分段）。
                   " (SELECT r.ref_id FROM recording_refs r"
                   "  WHERE r.event_id=e.event_id AND r.state='available'"
                   "  ORDER BY r.segment_start LIMIT 1) AS recording_ref_id,"
                   # 旧版切片（已不再生成），关联过的照旧可看。
                   " (SELECT l.evidence_id FROM event_evidence l"
                   "  WHERE l.event_id=e.event_id AND l.role='clip'"
                   "  ORDER BY l.created_at DESC LIMIT 1) AS clip_asset_id"
                   " FROM events e WHERE 1=1")
            params = []
            if camera:
                sql += " AND e.camera_id=?"
                params.append(camera)
            if state in ("open", "closed"):
                sql += " AND e.state=?"
                params.append(state)
            sql += " ORDER BY e.t_start DESC LIMIT ?"
            params.append(max(1, min(int(limit), 200)))
            rows = [dict(row) for row in store.conn.execute(sql, params)]
        finally:
            store.close()
        for row in rows:
            payload = row.pop("latest_payload", None)
            structured = None
            if payload:
                try:
                    structured = (json.loads(payload) or {}).get("structured")
                except ValueError:
                    structured = None
            # 结构化解析失败就是 None：读取方必须区分"没人"与"没解析出来"。
            row["structured"] = structured
            row["kinds"] = json.loads(row.pop("kinds_seen") or "[]")
            row["objects"] = json.loads(row.pop("object_refs") or "[]")
            row["initial_notification"] = row.pop("initial_text")
            # 没有描述时必须能解释原因：described / not_described / not_requested
            outcome = row.pop("understanding_outcome", None)
            if row["description_count"]:
                row["understanding"] = "described"
            elif outcome:
                row["understanding"] = "not_described:" + str(outcome)
            else:
                row["understanding"] = "not_requested"
        return {"events": rows, "source": "convergence", "available": True}

    def search_convergence_events(self, query, *, camera=None, limit=50,
                                  since=None, until=None, posture=None,
                                  people_min=None):
        """按描述内容检索事件。

        为什么必须有：用户的实际用法是「拿特征去找相关事件」——例如已知嫌疑人
        「白色上衣、短发、背着包」，要翻出历史上对得上的监控事件。没有检索入口，
        语义描述就只是展示品，无法参与找人。

        实现取向：多词按 AND 匹配（每个词都要在描述里出现），这样「白色 上衣」
        不会把只提到白色的全部命中；一次命中返回该事件的匹配描述与最佳帧证据，
        便于直接看画面核对。
        """
        from .event_store import EventStore
        path = getattr(self, "convergence_db", None)
        payload = {"available": True, "query": query, "events": [],
                   "matched": 0, "reason": None}
        if not path or not os.path.isfile(path):
            payload["available"] = False
            payload["reason"] = "convergence_unavailable"
            return payload
        terms = [term for term in str(query or "").split() if term]
        if not terms:
            payload["reason"] = "empty_query"
            return payload
        if len(terms) > 8:
            payload["reason"] = "too_many_terms"
            return payload
        store = EventStore(path)
        try:
            where = " AND ".join(["d.text LIKE ?"] * len(terms))
            params = ["%" + term + "%" for term in terms]
            sql = ("SELECT e.event_id, e.camera_id, e.t_start, e.t_last,"
                   " e.state, d.description_id, d.version, d.text,"
                   " d.model_ref, d.source, d.t_created, d.payload"
                   " FROM description_versions d"
                   " JOIN events e ON e.event_id=d.event_id"
                   " WHERE " + where)
            if camera:
                sql += " AND e.camera_id=?"
                params.append(camera)
            if since is not None:
                sql += " AND e.t_start>=?"
                params.append(float(since))
            if until is not None:
                sql += " AND e.t_start<=?"
                params.append(float(until))
            sql += " ORDER BY e.t_start DESC, d.version DESC LIMIT ?"
            params.append(int(limit))
            rows = store.conn.execute(sql, params).fetchall()
        except Exception:  # noqa: BLE001
            payload["available"] = False
            payload["reason"] = "query_failed"
            store.close()
            return payload
        grouped = {}
        for row in rows:
            # 结构化字段（人数/姿态/关系）放在描述载荷里；
            # 解析不出来就是 None，不能被当成"没有这些人"。
            structured = None
            try:
                structured = (json.loads(row["payload"] or "{}") or {}).get(
                    "structured")
            except ValueError:
                structured = None
            if posture and (not structured or posture not in
                            (structured.get("postures") or [])):
                continue
            if people_min is not None:
                count = (structured or {}).get("people_count")
                if count is None or count < int(people_min):
                    continue
            event_id = row["event_id"]
            entry = grouped.get(event_id)
            if entry is None:
                entry = {"event_id": event_id,
                         "camera": row["camera_id"],
                         "t_start": row["t_start"],
                         "t_last": row["t_last"],
                         "state": row["state"],
                         "structured": structured,
                         "descriptions": []}
                grouped[event_id] = entry
            entry["descriptions"].append({
                "description_id": row["description_id"],
                "version": row["version"],
                "text": row["text"],
                "model_ref": row["model_ref"],
                "source": row["source"],
                "t_created": row["t_created"],
                "structured": structured})
        # 每个事件补一个最佳帧证据，命中即可直接看画面核对。
        for entry in grouped.values():
            try:
                frame = store.frame_evidence_for_event(entry["event_id"])
            except Exception:  # noqa: BLE001
                frame = None
            entry["frame_evidence_id"] = (frame["evidence_id"]
                                          if frame else None)
        payload["events"] = list(grouped.values())
        payload["matched"] = len(grouped)
        store.close()
        return payload

    def convergence_recording_file(self, ref_id):
        """录像引用 → (分段文件绝对路径, None) 或 (None, 原因码)。

        路径只来自事件库登记，再按录像器的分段命名与日期目录校验。
        文件已被保留策略删除时把引用标为 missing。
        """
        from .event_store import EventStore
        from .recording_refs import resolve_segment_file
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return None, "unavailable"
        store = EventStore(path)
        try:
            row = store.get_recording_ref(ref_id)
            if row is None:
                return None, "not_found"
            full, reason = resolve_segment_file(row["segment_path"])
            if full is None and reason == "missing" \
                    and row["state"] != "missing":
                store.conn.execute(
                    "UPDATE recording_refs SET state='missing'"
                    " WHERE ref_id=?", (ref_id,))
                store.conn.commit()
            return full, reason
        finally:
            store.close()

    def convergence_event_detail(self, event_id):
        """新事件库的事件详情：观察、提醒、描述版本分别返回。"""
        from .event_store import EventStore
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return None
        store = EventStore(path)
        try:
            event = store.get_event(event_id)
            if event is None:
                return None
            detail = dict(event)
            detail["kinds"] = json.loads(detail.pop("kinds_seen") or "[]")
            detail["objects"] = json.loads(detail.pop("object_refs") or "[]")
            detail["observations"] = [dict(row) for row in store.conn.execute(
                "SELECT o.*, eo.role FROM event_observations eo"
                " JOIN observations o ON o.observation_id=eo.observation_id"
                " WHERE eo.event_id=? ORDER BY o.observed_at, o.sub",
                (event_id,))]
            detail["notifications"] = [dict(row) for row in
                                       store.notifications_of(event_id)]
            detail["descriptions"] = [dict(row) for row in
                                      store.description_versions(event_id)]
            # 描述滞后：首个描述相对事件开始晚了多久。模型吞吐有限，
            # 这个数字必须让用户看见，而不是让“没有描述”看起来像“没有变化”。
            lag = None
            for row in detail["descriptions"]:
                if row.get("t_created") is not None:
                    candidate = float(row["t_created"]) - float(detail["t_start"])
                    lag = candidate if lag is None else min(lag, candidate)
            detail["description_lag_s"] = (round(lag, 2)
                                           if lag is not None else None)
            # 裁图证据：按 event_evidence 关联取（同一张裁图可被多个事件
            # 引用）；旁挂元信息带出增强判断与来源。
            try:
                crops = []
                for row in store.evidence_of(event_id, role="crop")[:20]:
                    item = {key: row[key] for key in (
                        "evidence_id", "camera_id", "path", "sha256",
                        "size_bytes", "state", "created_at")}
                    try:
                        item["meta"] = (json.loads(row["meta"])
                                        if row["meta"] else None)
                    except ValueError:
                        item["meta"] = None
                    # 旧版曾把增强图当证据落盘（文件名或 crop_id 带
                    # -enhanced2x、元信息有 derived_from）；新版不再落盘。
                    meta = item["meta"] if isinstance(item["meta"], dict) \
                        else {}
                    item["is_enhanced"] = bool(
                        "-enhanced2x" in (item.get("path") or "")
                        or "-enhanced2x" in str(meta.get("crop_id") or "")
                        or meta.get("derived_from"))
                    crops.append(item)
                detail["crop_evidence"] = crops
            except Exception:  # noqa: BLE001
                detail["crop_evidence"] = []
            # 录像：事件只登记它在分段录像里的位置（不另切片）；前端用
            # 媒体片段 #t=起,止 直接从分段里播放对应区间。
            try:
                detail["recordings"] = [
                    _recording_ref_view(row)
                    for row in store.recording_refs_of(event_id)]
            except Exception:  # noqa: BLE001
                detail["recordings"] = []
            # 旧版切片（已不再生成）：关联过的照旧可看。
            try:
                detail["clip_evidence"] = [
                    {key: row[key] for key in (
                        "evidence_id", "camera_id", "path", "sha256",
                        "size_bytes", "state", "t_start", "t_end")}
                    for row in store.evidence_of(event_id, role="clip")[:5]]
            except Exception:  # noqa: BLE001
                detail["clip_evidence"] = []
            detail["understanding"] = store.understanding_state(event_id)
            detail["understanding_attempts"] = [
                dict(row) for row in store.understanding_attempts_of(event_id)]
            detail["rule_decisions"] = [dict(row) for row in
                                        store.rule_decisions_of(event_id)]
            # 用户反馈（闭环第 7 步）与它带来的学习效果（第 8 步）：
            # 前端“标记误报/命名”面板读这三项；learning 说明这件事
            # 是否因为你以前的标记而被静默或自动命名。
            try:
                from . import convergence_feedback as feedback
                detail["user_feedback"] = feedback.feedback_rows(
                    store.conn, event_id)
                detail["user_feedback_current"] = feedback.feedback_current(
                    store.conn, event_id)
                detail["user_feedback_write_supported"] = True
                detail["learning"] = feedback.learning_state(store.conn,
                                                             event_id)
            except Exception:  # noqa: BLE001
                detail["user_feedback"] = None
                detail["user_feedback_write_supported"] = False
                detail["learning"] = None
            return detail
        finally:
            store.close()

    def convergence_record_feedback(self, event_id, *, display_name=None,
                                    misreport=None, request_id=None):
        """收敛事件的误报/命名反馈；事件不在新库返回 None（交给旧库）。"""
        from .event_store import EventStore
        from . import convergence_feedback as feedback
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return None
        store = EventStore(path)
        try:
            if store.get_event(event_id) is None:
                return None
            return feedback.record_feedback(
                store.conn, event_id, display_name=display_name,
                misreport=misreport, request_id=request_id)
        except Exception:  # noqa: BLE001
            return {"status": "feedback_unavailable"}
        finally:
            store.close()

    def convergence_confirm_description(self, event_id, description_id,
                                      *, cache=None):
        """用户确认某条描述 → 写入习惯化缓存。

        只有**人工确认**才入缓存；键的五元从真实事件与证据帧派生，
        任一缺失即拒绝（不猜）。
        """
        from .event_store import EventStore
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return {"ok": False, "reason": "convergence_unavailable"}
        if cache is None:
            return {"ok": False, "reason": "cache_unavailable"}
        store = EventStore(path)
        try:
            event = store.get_event(event_id)
            if event is None:
                return {"ok": False, "reason": "event_not_found"}
            rows = [dict(row) for row in store.description_versions(event_id)]
            target = [row for row in rows
                      if row["description_id"] == description_id]
            if not target:
                return {"ok": False, "reason": "description_not_found"}
            text = target[0].get("text")
            payload = target[0].get("payload")
            object_facts = ()
            model_full_text = ""
            model_full_text_truncated = False
            if isinstance(payload, str):
                try:
                    _parsed = json.loads(payload)
                except ValueError:
                    _parsed = {}
                object_facts = tuple(_parsed.get("object_facts") or ())
                # 第 71 轮：确认入缓存时把源描述的模型全文一并带上——
                # 命中侧才有同级文本可判缺口；不带就只能 stored_text_only。
                _full = _parsed.get("model_full_text")
                if isinstance(_full, str) and _full.strip():
                    model_full_text = _full
                    model_full_text_truncated = bool(
                        _parsed.get("model_full_text_truncated"))
            # 场景基线需要证据帧；没有帧就无法形成稳定键，直接拒绝。
            # 用本事件自己的证据帧；v11 前的旧库没有链接时退回同相机任一帧。
            frame_row = store.frame_evidence_for_event(event_id)
            if frame_row is None:
                frame_row = store.conn.execute(
                    "SELECT path FROM evidence WHERE kind='frame'"
                    " AND camera_id=? AND state='available'"
                    " ORDER BY created_at DESC LIMIT 1",
                    (event["camera_id"],)).fetchone()
            if frame_row is None:
                return {"ok": False, "reason": "baseline_frame_missing"}
            base_root = os.path.dirname(os.path.abspath(path))
            frame_path = os.path.join(base_root, frame_row["path"])
            try:
                import cv2
                frame = image_io.imread(frame_path)
            except Exception:  # noqa: BLE001
                frame = None
            if frame is None:
                return {"ok": False, "reason": "baseline_frame_unreadable"}
            from .p4_habituation import (motion_grid_signature, pattern_key,
                                         scene_baseline_hash)
            baseline = scene_baseline_hash(frame)
            grid = motion_grid_signature([])
            classes = tuple(str(item).split("×")[0]
                            for item in object_facts if isinstance(item, str))
            key = pattern_key(camera_id=event["camera_id"],
                              baseline_hash=baseline,
                              grid_signature=grid, classes=classes,
                              model_ref=target[0].get("model_ref") or "unknown")
            if key is None:
                return {"ok": False, "reason": "key_incomplete"}
            # L3 reuse requires the exact recorded input identity.  An older
            # description without it remains a legacy entry and cannot enter
            # the enabled four-layer path.
            from .p4_habituation import layer_pattern_key
            try:
                material = json.loads(payload or "{}").get("l3_material_fingerprint")
            except (TypeError, ValueError):
                material = None
            if material:
                key = layer_pattern_key(key, material)
            # 经验条目必须带事实指纹：复用前要核对“是不是同一种情形”。
            from .experience import build_entry
            # 条目指纹必须与“复用时的计算方式”一致：复用发生在模型调用前，
            # 那时只有对象事实可用，所以这里也只按对象事实生成指纹。
            entry = build_entry(text=text, structured=None,
                                object_facts=object_facts,
                                model_ref=target[0].get("model_ref"))
            # 记下来源事件：界面据此回答“这条经验是从哪件事学会的”。
            entry["source_event_id"] = event["event_id"]
            entry["camera_id"] = event["camera_id"]
            if model_full_text:
                entry["model_full_text"] = model_full_text
                entry["model_full_text_truncated"] = model_full_text_truncated
            stored = cache.put(key, text, confirmed=True,
                               extra=entry)
            return {"ok": bool(stored), "key": key,
                    "reason": None if stored else "not_stored"}
        finally:
            store.close()

    def convergence_notification_action(self, notification_id, action):
        """收敛通知回执/人工确认：只改通知状态，不碰事件与描述。"""
        from .event_store import EventStore
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return "unavailable"
        store = EventStore(path)
        try:
            if action == "ack":
                return "ok" if store.acknowledge_notification(
                    notification_id) else "unknown"
            if action == "confirm":
                return "ok" if store.confirm_notification(
                    notification_id) else "unknown"
            return "invalid_action"
        finally:
            store.close()

    # ---- 事件事实 v2（用户可见事件；旧 /api/events 语义保持不变） ----

    def list_event_facts_v2(self, camera=None, state=None, limit=50):
        """事件事实列表；服务即"工作台可读取"（generated→available，幂等）。

        收敛库已挂载时**优先**返回新库事件：前端时间线必须与后端同源，
        否则会出现"后端写新库、前端读旧库"的断联（P0 核心问题）。
        """
        bridged = self._convergence_event_rows(camera=camera, state=state,
                                               limit=limit)
        if bridged is not None:
            return {"events": bridged, "source": "convergence"}
        from .db import list_event_facts, mark_notification_available
        conn = self._conn()
        try:
            try:
                rows = list_event_facts(conn, camera=camera, state=state,
                                        limit=limit)
            except sqlite3.Error:
                # 旧库为空或未初始化（无 event_facts 表）：返回空列表，
                # 不能让整个时间线接口失败。
                return {"events": []}
            # 关闭时读取不再把 generated 改为 available，等用户显式确认。
            # 第 35 轮：告警/通知确认改为可选插件；新配置默认关闭。
            ack_enabled = self._notify_ack_enabled()
            for row in rows:
                if row.get("initial_notification_state") == "generated" \
                        and row.get("initial_notification_id"):
                    if ack_enabled and mark_notification_available(
                            conn, row["initial_notification_id"],
                            at=time.time()):
                        row["initial_notification_state"] = "available"
        finally:
            conn.close()
        for row in rows:
            row["best_frame"] = (
                {"asset_id": row["best_frame_asset_id"],
                 "content_url": "/api/evidence/"
                                + quote(row["best_frame_asset_id"])}
                if row.get("best_frame_asset_id") else None)
            row.pop("best_frame_asset_id", None)
            row.pop("initial_notification_id", None)
        return {"events": rows}

    def _convergence_event_detail(self, event_id):
        """新库事件详情（前端详情面板同源）；不在新库返回 None。"""
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path) or not event_id:
            return None
        try:
            detail = self.convergence_event_detail(event_id)
        except Exception:  # noqa: BLE001
            return None
        if detail is None:
            return None
        # 前端详情面板读 d.camera / d.t_start；新库用 camera_id，
        # 必须显式补别名，否则标题与时间显示为空。
        if "camera" not in detail and detail.get("camera_id"):
            detail["camera"] = detail["camera_id"]
        detail.setdefault("source", "convergence")
        return detail

    def _convergence_event_rows(self, *, camera=None, state=None, limit=50):
        """把新库事件映射成前端时间线需要的行；未挂载返回 None。"""
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return None
        try:
            from .event_store import EventStore
            store = EventStore(path)
        except Exception:  # noqa: BLE001
            return None
        try:
            clauses = []
            params = []
            if camera:
                clauses.append("camera_id=?")
                params.append(camera)
            if state:
                clauses.append("state=?")
                params.append(state)
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = store.conn.execute(
                "SELECT event_id, camera_id, t_start, t_last, t_end,"
                " end_reason, state, kinds_seen, object_refs"
                " FROM events" + where +
                " ORDER BY t_start DESC LIMIT ?",
                (*params, int(limit))).fetchall()
        except Exception:  # noqa: BLE001
            store.close()
            return None
        mapped = []

        def learning_of(event_id):
            try:
                from . import convergence_feedback as feedback
                state_ = feedback.learning_state(store.conn, event_id)
                current = feedback.feedback_current(store.conn, event_id)
            except Exception:  # noqa: BLE001
                return None
            if state_ is None and not any(current.values()):
                return None
            return {**(state_ or {}), "user_name": current["display_name"],
                    "user_misreport": current["misreport"]}

        for row in rows:
            event_id = row["event_id"]
            try:
                understanding = store.understanding_state(event_id)
            except Exception:  # noqa: BLE001
                understanding = None
            try:
                description_count = len(store.description_versions(event_id))
            except Exception:  # noqa: BLE001
                description_count = 0
            mapped.append({
                "event_id": event_id,
                "camera": row["camera_id"],
                "t_start": row["t_start"],
                "t_last": row["t_last"],
                "t_end": row["t_end"],
                "end_reason": row["end_reason"],
                "state": row["state"],
                "kinds": json.loads(row["kinds_seen"] or "[]"),
                "objects": json.loads(row["object_refs"] or "[]"),
                "description_count": description_count,
                "understanding": understanding,
                "learning": learning_of(event_id),
                "source": "convergence",
            })
        store.close()
        return mapped

    def event_fact_detail(self, event_id):
        """事件事实详情：原始观察/描述版本/规则升级/提醒状态四类身份分开。

        证据走受控 asset_id 与既有读取端点；来源时间不可信时不给端到端时延。
        找不到返回 None；本机路径与凭据绝不进入响应。
        """
        bridged = self._convergence_event_detail(event_id)
        if bridged is not None:
            return bridged
        from .db import get_event_fact
        conn = self._conn()
        try:
            try:
                detail = get_event_fact(conn, event_id)
            except sqlite3.Error:
                # 旧库为空：视为事件不存在，而不是让接口 500。
                detail = None
            if detail is not None:
                detail["user_feedback"] = self._user_feedback_rows(
                    conn, event_id, owner_kind="fact")
                detail["user_feedback_current"] = self._user_feedback_current(
                    conn, event_id, owner_kind="fact")
                detail["user_feedback_write_supported"] = self._user_feedback_supported("fact")
        finally:
            conn.close()
        if detail is None:
            return None
        timestamp_kind = None
        try:
            payload = json.loads(detail.get("payload") or "{}")
            if isinstance(payload, dict):
                timestamp_kind = payload.get("timestamp_kind")
        except (TypeError, ValueError):
            timestamp_kind = None
        detail.pop("payload", None)
        for key in ("bbox_first", "bbox_last"):
            try:
                detail[key] = json.loads(detail[key]) if detail.get(key) \
                    else None
            except (TypeError, ValueError):
                detail[key] = None
        asset_id = detail.pop("best_frame_asset_id", None)
        detail["best_frame"] = (
            {"asset_id": asset_id,
             "content_url": "/api/evidence/" + quote(asset_id)}
            if asset_id else None)
        # 旧链路不再导出事件片段；保留字段形状，页面据此显示"暂无"。
        detail["recording"] = None
        for item in detail["descriptions"]:
            try:
                item["evidence_refs"] = json.loads(
                    item.get("evidence_refs") or "[]")
            except (TypeError, ValueError):
                item["evidence_refs"] = []
            try:
                payload_d = json.loads(item.get("payload") or "{}")
            except (TypeError, ValueError):
                payload_d = {}
            if not isinstance(payload_d, dict):
                payload_d = {}
            item["observed"] = payload_d.get("observed")
            item["inference"] = payload_d.get("inference")
            item["evidence_digest"] = payload_d.get("evidence_digest")
            item["model_id"] = payload_d.get("model_id")
            # C153 车道E：跨窗口追加版本所在的事件阶段（逐版本）。白名单折出，
            # 不回传原始 payload；无/坏结构 → None，由页面显示明确缺失。
            item["progress"] = bounded_event_progress(payload_d)
            item.pop("payload", None)
        for item in detail["notifications"]:
            # 时延字段只说可证实的真话：
            # created_delay_s = 事件时间→提醒创建（须源时间可信、非负）
            # display_delay_s = 创建→客户端显示回执（服务端同钟；仍非人工已读）
            # end_to_end_latency_s 恒 null（已废弃：端到端"用户收到"时延不可测）
            trusted = timestamp_kind == "source_capture"
            created_delay = None
            display_delay = None
            if trusted and item.get("t_event") is not None                     and item.get("created_at") is not None:
                delta = float(item["created_at"]) - float(item["t_event"])
                if delta >= 0:
                    created_delay = round(delta, 3)
            if item.get("acknowledged_at") is not None                     and item.get("created_at") is not None:
                delta = (float(item["acknowledged_at"])
                         - float(item["created_at"]))
                if delta >= 0:
                    display_delay = round(delta, 3)
            item["created_delay_s"] = created_delay
            item["display_delay_s"] = display_delay
            item["end_to_end_latency_s"] = None
            item["user_confirmed"] = item.get("user_confirmed_at") is not None
        # 语义更新状态（第一切片）：v1 恒可看；无 v2/失败/处理中如实区分；
        # 不泄露本机路径、相机凭据或模型内部错误原文（只给固定 reason）。
        updater = getattr(self, "semantic", None)
        if updater is not None and hasattr(updater, "event_state"):
            detail["semantic"] = updater.event_state(event_id)
        else:
            detail["semantic"] = {"state": "none", "reason": None}
        has_v2 = any(d["source"] == "vlm" for d in detail["descriptions"])
        if has_v2 and detail["semantic"]["state"] == "none":
            detail["semantic"] = {"state": "published", "code": None,
                                  "attempts": None}
        if not has_v2:
            detail["semantic_note"] = "暂未生成进一步理解"
        return detail

    def list_initial_notifications_v2(self, limit=20, cursor=None,
                                      kind="initial_fact"):
        """初始事实提醒列表（游标分页）；服务即"可读取"（幂等转 available）。

        排序 (created_at DESC, notification_id DESC)；next_cursor 只在本页
        取满时给出（页尾即遍历尽头）。单条长期未确认不影响其他提醒分页。
        """
        bridged = self._convergence_notifications(
            limit=limit, cursor=cursor, kind=kind)
        if bridged is not None:
            return bridged
        from .db import list_initial_notifications, mark_notification_available
        decoded = None
        if cursor:
            decoded = _decode_notify_cursor(cursor)   # 非法游标 → ValueError
        conn = self._conn()
        try:
            try:
                rows = list_initial_notifications(conn, limit=limit,
                                                  cursor=decoded, kind=kind)
            except sqlite3.Error:
                # 旧库为空（无 event_notifications 表）：返回空列表，
                # 不让提醒横幅整体失败。
                return {"notifications": [], "next_cursor": None}
            # 第 36 轮：旧库回退路径同样要服从 notify_ack_enabled。
            # 此前这里无条件把 generated 改成 available，新配置默认关闭
            # 在新库不可用（未挂载或读失败）时就不生效——旧库回退不得例外。
            ack_enabled = self._notify_ack_enabled()
            for row in rows:
                # 用户主动确认（user_confirmed_at）≠ 客户端已显示回执；
                # 布尔化下发，工作台据此决定是否还提供确认按钮。
                row["user_confirmed"] = row.get("user_confirmed_at") is not None
                if ack_enabled and row.get("state") == "generated":
                    if mark_notification_available(
                            conn, row["notification_id"], at=time.time()):
                        row["state"] = "available"
        finally:
            conn.close()
        next_cursor = None
        if len(rows) == limit and rows:
            next_cursor = _encode_notify_cursor(rows[-1])
        return {"notifications": rows, "next_cursor": next_cursor}

    def _convergence_notifications(self, *, limit=20, cursor=None,
                                   kind="initial_fact"):
        """从新库读提醒；未挂载新库返回 None（保持旧行为）。

        排序与分页语义与旧实现一致：(created_at DESC, notification_id DESC)，
        仅在整页取满时给 next_cursor。
        """
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(path):
            return None
        decoded = _decode_notify_cursor(cursor) if cursor else None
        try:
            from .event_store import EventStore
            store = EventStore(path)
        except Exception:  # noqa: BLE001
            return None
        try:
            sql = ("SELECT notification_id, event_id, kind, channel, t_event,"
                   " created_at, acknowledged_at, user_confirmed_at, state,"
                   " text FROM notifications WHERE kind=?")
            params = [kind]
            if decoded is not None:
                sql += (" AND (created_at < ? OR (created_at = ?"
                        " AND notification_id < ?))")
                params.extend([decoded[0], decoded[0], decoded[1]])
            sql += " ORDER BY created_at DESC, notification_id DESC LIMIT ?"
            params.append(int(limit))
            rows = [dict(row) for row in store.conn.execute(sql, params)]
            # 服务即"可读取"：generated → available（幂等）。
            # 第 35 轮：告警/通知确认改为可选插件；新配置默认关闭。
            ack_enabled = self._notify_ack_enabled()
            for row in rows:
                row["user_confirmed"] = row.get("user_confirmed_at") is not None
                if ack_enabled and row.get("state") == "generated":
                    store.conn.execute(
                        "UPDATE notifications SET state='available'"
                        " WHERE notification_id=? AND state='generated'",
                        (row["notification_id"],))
                    row["state"] = "available"
            store.conn.commit()
        except Exception:  # noqa: BLE001
            store.close()
            return None
        store.close()
        next_cursor = None
        if len(rows) == int(limit) and rows:
            next_cursor = _encode_notify_cursor(rows[-1])
        return {"notifications": rows, "next_cursor": next_cursor,
                "source": "convergence"}

    def acknowledge_notification(self, notification_id):
        """客户端渲染回执：幂等确认；未知 id 返回 None（404），重复回执 False。

        提醒可能来自两处：旧库 event_notifications，或收敛链事件库
        notifications。只查旧库的话，收敛部署下每条回执都 404，工作台会按
        指数退避一直重试，而提醒永远停在“未确认”（实测）。
        """
        from .db import acknowledge_notification
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT notification_id FROM event_notifications"
                " WHERE notification_id=?", (notification_id,)).fetchone()
            if row is not None:
                return acknowledge_notification(conn, notification_id,
                                                at=time.time())
        finally:
            conn.close()
        path = getattr(self, "convergence_db", None)
        if not path or not os.path.isfile(str(path)):
            return None
        try:
            from .event_store import EventStore
            store = EventStore(str(path))
        except Exception:  # noqa: BLE001
            return None
        try:
            found = store.conn.execute(
                "SELECT notification_id FROM notifications"
                " WHERE notification_id=?", (notification_id,)).fetchone()
            if found is None:
                return None
            return store.acknowledge_notification(notification_id)
        except Exception:  # noqa: BLE001
            return None
        finally:
            store.close()


def _source_frame_payload(source_ref, offset_s):
    """从源片按媒体偏移取一帧，返回 source_frame 端点 payload（解法⑤）。

    只读操作：绝不写任何文件；VideoCapture 在 finally 中释放，不泄漏
    句柄。失败分支如实区分，不给桌面黑帧假象：
    - source_missing：source_ref 不是已存在的普通文件（目录/设备/远端
      URL 一律算缺失，绝不把路径当流打开）；
    - source_unreadable：cv2 不可用、文件打不开或成功读到的帧无法
      编码；
    - offset_beyond_media：偏移超出视频时长（按帧数/fps 换算预判，或
      实际读到 EOF）。
    """
    if not source_ref or not os.path.isfile(source_ref):
        return {"ok": False, "reason_kind": "source_missing"}
    try:
        import cv2
    except Exception:  # noqa: BLE001
        return {"ok": False, "reason_kind": "source_unreadable"}
    cap = None
    try:
        cap = cv2.VideoCapture(source_ref)
        if not cap.isOpened():
            return {"ok": False, "reason_kind": "source_unreadable"}
        frames = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        fps = cap.get(cv2.CAP_PROP_FPS)
        duration_s = None
        if fps and fps > 0 and frames and frames > 0:
            duration_s = float(frames) / float(fps)
        if duration_s is not None and offset_s > duration_s:
            return {"ok": False, "reason_kind": "offset_beyond_media"}
        cap.set(cv2.CAP_PROP_POS_MSEC, offset_s * 1000.0)
        ok, frame = cap.read()
        if not ok or frame is None:
            return {"ok": False, "reason_kind": "offset_beyond_media"}
        try:
            ok_enc, encoded = cv2.imencode(".jpg", frame)
        except (cv2.error, TypeError, ValueError):
            ok_enc, encoded = False, None
        if not ok_enc or encoded is None:
            return {"ok": False, "reason_kind": "source_unreadable"}
        height, width = frame.shape[:2]
        return {
            "ok": True,
            "image_base64": base64.b64encode(
                encoded.tobytes()).decode("ascii"),
            "width": int(width),
            "height": int(height),
            "offset_s": offset_s,
        }
    except Exception:  # noqa: BLE001
        return {"ok": False, "reason_kind": "source_unreadable"}
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:  # noqa: BLE001
                pass


def _materials_pool_from_state(state):
    """从工作台状态找材料池对象（容量淘汰内存账的唯一载体）。

    归属核查（第一版）：池（``EventMaterialPool``）挂在 L2 运行时的
    ``event_materials`` 属性上（``scam/l2_runtime.py`` 构造点）；
    Linux NVR 运行时当前未接池，``state.runtime`` 上通常无该属性。
    两处都找不到 → None——端点如实报 ledger_unavailable，不伪造空账。
    """
    for holder in (getattr(state, "runtime", None),
                   getattr(state, "l2", None)):
        pool = getattr(holder, "event_materials", None)
        if pool is not None and callable(getattr(pool, "snapshot", None)):
            return pool
    return None


def _probe_path(path):
    """最小成本存在性探测：os.path.isfile（目录/设备/URL 一律算不在）。

    不打开、不解码文件——可读性/完整性由真正取帧的端点负责。
    """
    try:
        return bool(path) and os.path.isfile(path)
    except (OSError, TypeError, ValueError):
        return False


def _frame_time_s(row):
    """帧观察钟秒值（t_capture_ms → 秒；缺值 None）。仅用于落在录像段
    时间窗时的偏移建议，不冒充精确帧定位。"""
    value = row.get("t_capture_ms")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        return None
    return value / 1000.0


def _materials_retrieval_payload(state, event_id=None, camera_id=None,
                                 limit=200):
    """容量淘汰帧的可取回核对面（解法④「被选帧丢掉后还能取回」）。

    只回答"能不能取回、从哪取"：逐条对淘汰行的定位字段做最小成本探测
    （os.path.isfile），**不解码视频**——真正取帧由
    /api/ui/analyze/source_frame 与 /api/ui/events/<id>/source_playback
    承担。淘汰账本是 EventMaterialPool 的进程内存账（无持久化）：
    - 拿不到池对象 → items=[] + gaps=[{"kind": "ledger_unavailable",
      ...}]（原因写明 ledger_not_persisted），不把查不到说成没淘汰；
    - 未接 convergence_db → items=[] + gaps=[{"kind":
      "store_unavailable", ...}]（事件↔录像段/源片映射无从查证）；
    - 池计数显示淘汰总数多于内存账可见行数 → 记 ledger_window_truncated
      缺口（有界账滚出的旧行无持久化可补）。

    每个 item：帧身份与定位字段集（录像段 path+offset / 源片
    path+offset_s / 时间戳，凡淘汰行已有的定位字段如实透传）、
    evict_reason、recording/source 两个取回去向（含 exists）、
    retrievable 布尔与取不到时的 unavailable_reason
    （segment_missing/source_missing/segment_and_source_missing/
    no_retrieval_location——本端点只做 isfile 探测，不产生
    unreadable 结论）。
    """
    from .event_store import EventStore
    gaps = []
    pool = _materials_pool_from_state(state)
    db = getattr(state, "convergence_db", None)
    store = None
    if db:
        try:
            store = EventStore(db)
        except Exception:  # noqa: BLE001
            store = None
    try:
        if store is None:
            gaps.append({
                "kind": "store_unavailable",
                "reason": "convergence db not wired; event-to-recording"
                          " mapping unverifiable"})
            if pool is None:
                gaps.append({
                    "kind": "ledger_unavailable",
                    "reason": "capacity eviction ledger is in-memory only"
                              " and not persisted (ledger_not_persisted);"
                              " no live pool under state.runtime/state.l2"})
            return {"event_id": event_id, "items": [], "count": 0,
                    "gaps": gaps}
        if pool is None:
            gaps.append({
                "kind": "ledger_unavailable",
                "reason": "capacity eviction ledger is in-memory only and"
                          " not persisted (ledger_not_persisted); no live"
                          " pool under state.runtime/state.l2"})
            return {"event_id": event_id, "items": [], "count": 0,
                    "gaps": gaps}
        try:
            rows = store.list_capacity_evictions(
                event_id=event_id, camera_id=camera_id,
                limit=limit, ledger=pool)
        except Exception as exc:  # noqa: BLE001
            gaps.append({"kind": "ledger_error",
                         "reason": type(exc).__name__})
            return {"event_id": event_id, "items": [], "count": 0,
                    "gaps": gaps}

        # 有界账窗口缺口：池计数比内存账可见行多 → 更早淘汰已滚出窗口。
        # 用未过滤未截断的可见行数比较，避免把 limit 截断误报成账本缺口。
        try:
            snap = pool.snapshot()
            snap_counts = snap.get("counts") or {}
            total_evicted = snap_counts.get("frames_evicted")
            visible = set()
            for page in snap.get("events") or ():
                if not isinstance(page, dict):
                    continue
                for row in page.get("evictions") or ():
                    if isinstance(row, dict):
                        visible.add((row.get("reason"),
                                     row.get("event_id"),
                                     row.get("frame_id"),
                                     row.get("material_id"),
                                     row.get("at_mono_ms")))
            for row in snap.get("recent_evictions") or ():
                if isinstance(row, dict):
                    visible.add((row.get("reason"), row.get("event_id"),
                                 row.get("frame_id"),
                                 row.get("material_id"),
                                 row.get("at_mono_ms")))
            if isinstance(total_evicted, int) \
                    and total_evicted > len(visible):
                gaps.append({
                    "kind": "ledger_window_truncated",
                    "reason": "bounded in-memory ledger holds %d visible"
                              " rows; pool counts.frames_evicted=%d; older"
                              " rows rolled out and were never persisted"
                              % (len(visible), total_evicted)})
        except Exception:  # noqa: BLE001
            pass

        # 逐事件的取回去向（每事件最多查一次库）。
        event_ids = []
        for row in rows:
            eid = row.get("event_id")
            if eid and eid not in event_ids:
                event_ids.append(eid)
        recordings_by_event = {}
        source_by_event = {}
        for eid in event_ids:
            refs = []
            try:
                refs = [dict(ref)
                        for ref in (store.recording_refs_of(eid) or [])]
            except Exception:  # noqa: BLE001
                refs = []
            recordings_by_event[eid] = refs
            entry = None
            try:
                event_row = store.get_event(eid)
                event_row = dict(event_row) if event_row is not None else None
            except Exception:  # noqa: BLE001
                event_row = None
            run_id = (event_row or {}).get("run_id") or None
            if run_id:
                try:
                    run_row = store.get_run(run_id)
                    run_row = dict(run_row) if run_row is not None else None
                except Exception:  # noqa: BLE001
                    run_row = None
                if run_row is not None \
                        and str(run_row.get("mode") or "") == "analyze" \
                        and run_row.get("source_ref"):
                    offset = None
                    try:
                        offset = store.max_event_media_offset_s(eid)
                    except Exception:  # noqa: BLE001
                        offset = None
                    entry = {"path": run_row.get("source_ref"),
                             "offset_s": offset}
            source_by_event[eid] = entry

        items = []
        for row in rows:
            ref = row.get("retrieval_ref") \
                if isinstance(row.get("retrieval_ref"), dict) else {}
            eid = row.get("event_id")
            frame_t_s = _frame_time_s(row)

            # -- 录像段去向：行内自带 segment_path 优先，其次事件录像引用 --
            recording_candidates = []
            embedded_segment = ref.get("segment_path")
            if embedded_segment:
                recording_candidates.append({
                    "ref_id": ref.get("ref_id") or ref.get("recording_ref_id"),
                    "segment_path": embedded_segment,
                    "offset_start_s": ref.get("offset_start_s"),
                    "offset_end_s": ref.get("offset_end_s"),
                    "offset_s": None,
                })
            for eref in recordings_by_event.get(eid, []):
                seg = eref.get("segment_path")
                if not seg:
                    continue
                suggest = None
                if frame_t_s is not None \
                        and isinstance(eref.get("t_start"), (int, float)) \
                        and isinstance(eref.get("t_end"), (int, float)) \
                        and eref["t_start"] <= frame_t_s <= eref["t_end"] \
                        and isinstance(eref.get("offset_start_s"),
                                       (int, float)):
                    suggest = round(
                        eref["offset_start_s"]
                        + (frame_t_s - eref["t_start"]), 3)
                recording_candidates.append({
                    "ref_id": eref.get("ref_id"),
                    "segment_path": seg,
                    "offset_start_s": eref.get("offset_start_s"),
                    "offset_end_s": eref.get("offset_end_s"),
                    "offset_s": suggest,
                })
            recording = None
            for cand in recording_candidates:
                if _probe_path(cand.get("segment_path")):
                    recording = dict(cand)
                    break
            if recording is None and recording_candidates:
                recording = dict(recording_candidates[0])
            if recording is not None:
                recording["exists"] = _probe_path(
                    recording.get("segment_path"))

            # -- 源片去向：行内 source_path 优先，其次 analyze 运行源片 --
            source = None
            source_ctx = source_by_event.get(eid) or {}
            source_path = ref.get("source_path") or source_ctx.get("path")
            if source_path:
                offset = ref.get("media_offset_s")
                if offset is None:
                    offset = source_ctx.get("offset_s")
                if offset is None:
                    offset = ref.get("offset_s")
                source = {"path": source_path, "offset_s": offset,
                          "exists": _probe_path(source_path)}

            has_recording_file = bool(recording and recording.get("exists"))
            has_source_file = bool(source and source.get("exists"))
            if has_recording_file or has_source_file:
                retrievable = True
                unavailable = None
            elif recording is None and source is None:
                retrievable = False
                unavailable = "no_retrieval_location"
            elif recording is None:
                retrievable = False
                unavailable = "source_missing"
            elif source is None:
                retrievable = False
                unavailable = "segment_missing"
            else:
                retrievable = False
                unavailable = "segment_and_source_missing"

            item = {
                "event_id": eid,
                "camera_id": row.get("camera_id"),
                "frame_id": row.get("frame_id"),
                "role": row.get("role"),
                "positional_role": row.get("positional_role"),
                "evict_reason": row.get("reason"),
                "t_capture_ms": row.get("t_capture_ms"),
                "timestamp_kind": row.get("timestamp_kind"),
                "media_offset_s": row.get("media_offset_s")
                if row.get("media_offset_s") is not None
                else ref.get("media_offset_s"),
                "observed_at": row.get("observed_at")
                if row.get("observed_at") is not None
                else ref.get("observed_at"),
                "locator": dict(ref),
                "recording": recording,
                "source": source,
                "retrievable": retrievable,
                "unavailable_reason": unavailable,
            }
            items.append(item)
        return {"event_id": event_id, "items": items, "count": len(items),
                "gaps": gaps}
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass


# ---- 相机热加载第二片：处理器侧入队助手 --------------------------------

def _configured_camera_entry(state, camera_id):
    """场所档案里该相机的**完整配置项**（深拷贝；交给 runtime.add_camera）。

    运行时会长期持有这份 dict（cameras 只读快照整体替换，但条目本身
    被引用），深拷贝隔离后续配置写路径对同一对象的就地改动。
    档案读不到 / 找不到该 id → None：处理器据此回 restart_required，
    绝不拿半份配置假装能热加。
    """
    path = getattr(state, "config_path", None)
    if not path or not os.path.isfile(str(path)):
        return None
    try:
        venue = state._venue_arg(None)
    except Exception:  # noqa: BLE001
        return None
    for item in (venue.get("cameras") or []):
        if isinstance(item, dict) \
                and str(item.get("id") or "") == str(camera_id):
            try:
                return json.loads(json.dumps(item))
            except (TypeError, ValueError):
                return None
    return None


def _camera_hot_reload_enqueue(state, camera_id, op, camera=None):
    """热加载原语可用 → 入队并返回 "queued"；否则 "restart_required"。

    restart_required 分支**不入队**（空态一律 restart_required，不伪造
    排队进度）；入队成功与否不由响应再确认——应用线程把终态写进
    _camera_op_status，经 camera_rows.runtime_status 逐行透出。
    """
    if not state.camera_hotreload_available():
        return "restart_required"
    state.queue_camera_op(op, camera_id, camera=camera)
    return "queued"


class WorkbenchHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    # -- 授权与审计 ---------------------------------------------------
    def _session(self):
        """解析当前请求的角色与会话（未启用授权时按本机管理员）。"""
        from .access import resolve
        cfg = getattr(self.server.state, "access", None) or {}
        return resolve(cfg, self.headers)

    def _audit(self, session, action, target, result, detail=None):
        """写一条审计。失败不影响主流程——审计不能成为可用性的单点。"""
        try:
            from .audit import record_path
            db = getattr(self.server.state, "convergence_db", None)
            record_path(db, actor=(session.get("actor") or "anonymous"),
                        role=(session.get("role") or "none"),
                        action=action, target=target, result=result,
                        detail=detail)
        except Exception:  # noqa: BLE001
            pass

    def _authorize(self, capability, action, target=None):
        """能力校验 + 审计。返回 (session, 是否允许)。"""
        from .access import allowed
        session = self._session()
        ok = allowed(session, capability)
        self._audit(session, action, target, "ok" if ok else "denied",
                    detail=session.get("reason"))
        if not ok:
            self._json({"error": "forbidden", "capability": capability,
                        "reason": session.get("reason")}, 403)
        return session, ok

    def _serve_index(self):
        """入口页面：按需读取，资源地址带内容指纹；禁止任何缓存。

        页面文件缺失时回退到明确的错误页（不静默空白、不回退旧单文件）。
        """
        loaded = _load_index_html()
        body = (loaded or _INDEX_HTML_FALLBACK).encode("utf-8")
        self.send_response(200 if loaded else 500)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, relative):
        """静态资源：正确 MIME + no-store + 目录穿越防护。"""
        from . import ui_assets
        content, full = ui_assets.read_bytes(relative)
        if content is None:
            self._json({"error": "asset not found"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ui_assets.mime_for(full))
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def _ui_query(self):
        return parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}

    def _serve_ui_static_or_index(self, path):
        """`/ui/*`：目录根回退入口页，其余按文件发；越界一律 404。"""
        from . import ui_assets
        relative = ui_assets.static_path(path)
        if not relative:
            self._json({"error": "asset not found"}, 404)
            return
        if relative in ("", "index.html", "/"):
            self._serve_index()
            return
        self._serve_static(relative)

    def _jpeg(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _video(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _video_file(self, full_path, chunk=1 << 16):
        """按文件流式发送 MP4，支持单段 Range（浏览器拖动/跳到 #t= 起点）。

        分段可能仍在写入（分片 MP4）：长度取打开时的大小。
        """
        try:
            handle = open(full_path, "rb")
        except OSError:
            self._json({"error": "recording unavailable"}, 404)
            return
        with handle:
            size = os.fstat(handle.fileno()).st_size
            start, end = 0, size - 1
            status = 200
            header = self.headers.get("Range") if self.headers else None
            if header:
                match = re.match(r"^bytes=(\d*)-(\d*)$", header.strip())
                if match is None or (not match.group(1)
                                     and not match.group(2)):
                    self._range_unsatisfiable(size)
                    return
                if match.group(1):
                    start = int(match.group(1))
                    if match.group(2):
                        end = min(int(match.group(2)), size - 1)
                else:                       # bytes=-N：最后 N 字节
                    start = max(0, size - int(match.group(2)))
                if start >= size or start > end:
                    self._range_unsatisfiable(size)
                    return
                status = 206
            length = end - start + 1 if size else 0
            self.send_response(status)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header("Content-Range",
                                 "bytes %d-%d/%d" % (start, end, size))
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            handle.seek(start)
            remaining = length
            try:
                while remaining > 0:
                    block = handle.read(min(chunk, remaining))
                    if not block:
                        break
                    self.wfile.write(block)
                    remaining -= len(block)
            except (BrokenPipeError, ConnectionResetError):
                pass                        # 播放器中途取消，属正常

    def _range_unsatisfiable(self, size):
        self.send_response(416)
        self.send_header("Content-Range", "bytes */%d" % (size,))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _stream_last_id(self):
        """断线重连的起点：Last-Event-ID 头优先，其次 ?last_event_id=。"""
        header = None
        try:
            header = self.headers.get("Last-Event-ID") if self.headers else None
        except Exception:  # noqa: BLE001
            header = None
        if not header:
            query = parse_qs(self.path.split("?", 1)[1]) \
                if "?" in self.path else {}
            header = (query.get("last_event_id") or [None])[0]
        return header

    def _serve_stream(self):
        """Server-Sent Events：事件/描述变化时推送增量，替代盲轮询。

        只推**通知**，不推数据本体：前端收到后自行拉取最新列表，
        避免推送与库内容不一致。

        每条消息带 ``id:``（单调序号）与 ``data: {"seq": N, ...}``：
        断线重连时前端带 ``Last-Event-ID``，服务端先补发错过的消息，
        再转入实时推送；前端按 id + 版本去重，重复到达也不会重复渲染。
        """
        bus = getattr(self.server, "bus", None)
        if bus is None:
            self._json({"error": "stream unavailable"}, 503)
            return
        last_id = self._stream_last_id()
        subscriber = bus.subscribe()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            # 首帧立即回执，让前端确认连接已建立（带 retry 让浏览器按
            # 我们的 5 秒节奏重连，与前端自己的退避一致）。boot_id 是每次
            # 进程启动生成的新标识：前端据此清空去重表并全量重拉。
            self.wfile.write(b"retry: 5000\n")
            self._write_stream({"type": "hello", "t": time.time(),
                                "last_id": bus.last_seq(),
                                "boot_id": getattr(self.server, "boot_id", None)})
            # 补发：只补订阅之后仍未收到的那一段（订阅先于补发，避免漏）。
            for missed in bus.replay_since(last_id) if last_id else []:
                if not self._write_stream(missed):
                    return
            last_beat = time.time()
            while True:
                # 主动探测客户端是否已断开：等 1 秒无数据时探测连接，
                # 断开即退出并释放订阅（否则订阅会泄漏）。
                try:
                    payload = subscriber.get(timeout=1.0)
                except Exception:  # noqa: BLE001
                    payload = None
                if payload is not None:
                    if not self._write_stream(payload):
                        break
                    last_beat = time.time()
                elif not self._stream_alive():
                    break
                elif time.time() - last_beat >= 15.0:
                    # 心跳：保持连接并让代理不超时断开。
                    if not self._write_stream({"type": "ping",
                                               "t": time.time()}):
                        break
                    last_beat = time.time()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            bus.unsubscribe(subscriber)

    def _stream_alive(self):
        """探测 SSE 客户端是否仍连接；断开返回 False。"""
        try:
            import socket
            self.connection.setblocking(False)
            try:
                data = self.connection.recv(1, socket.MSG_PEEK)
            finally:
                self.connection.setblocking(True)
            return data != b""
        except (BlockingIOError, InterruptedError):
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _write_stream(self, payload, seq=None):
        """写一条 SSE 消息；失败返回 False（调用方负责退出）。

        有 ``seq`` 时同时写 ``id:`` 行：浏览器的事件流客户端会在自动重连时
        带着它作为 ``Last-Event-ID``，前端自己做重连时也读得到这个值。
        """
        try:
            seq_value = seq
            if seq_value is None:
                seq_value = (payload or {}).get("seq")
            prefix = ""
            if isinstance(seq_value, int) and seq_value > 0:
                prefix = "id: %d\n" % (seq_value,)
            data = json.dumps(payload, ensure_ascii=False)
            self.wfile.write((prefix + "data: " + data + "\n\n").encode("utf-8"))
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _png(self, body):
        """C141：裁图 PNG 响应——固定安全头（nosniff + no-store），零缓存。"""
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            self._serve_index()
            return
        if path.startswith("/assets/") or path.startswith("/js/"):
            self._serve_static(path.lstrip("/"))
            return
        if path == "/ui" or path.startswith("/ui/"):
            self._serve_ui_static_or_index(path)
            return
        if path in ("/icons.svg", "/favicon.svg"):
            self._serve_static("assets" + path)
            return
        if path == "/api/ready":
            from . import ui_api
            from .startup_checks import startup_checks
            payload = ui_api.ready_payload(self.server.state)
            from .instance_lock import _active, entry_root
            payload["checks"] = startup_checks(_active.get() or entry_root(None),
                config_path=getattr(self.server.state, 'config_path', None))
            self._json(payload)
            return
        if path == "/api/summary/today":
            from . import ui_api
            query = self._ui_query()
            self._json(ui_api.today_summary(
                self.server.state, day=(query.get("day") or [None])[0]))
            return
        if path == "/api/playback/timeline":
            from . import ui_api
            query = self._ui_query()
            payload = ui_api.playback_day(
                self.server.state,
                camera=(query.get("camera") or [None])[0],
                day=(query.get("day") or [None])[0])
            self._json(payload)
            return
        if path == "/api/ui/settings":
            from . import ui_api
            self._json(ui_api.settings_view(self.server.state))
            return
        if path == "/api/ui/rules":
            from . import ui_api
            self._json(ui_api.rules_view(self.server.state))
            return
        if path == "/api/storage/usage":
            from . import ui_api
            self._json(ui_api.storage_usage(self.server.state))
            return
        if path == "/api/stats/contribution":
            from . import ui_api  # noqa: F401  (保持模块加载顺序一致)
            db = getattr(self.server.state, "convergence_db", None)
            try:
                from .layer_contribution import collect
                self._json(collect(db))
            except Exception:  # noqa: BLE001
                self._json({"available": False,
                            "reason": "contribution_unavailable"}, 503)
            return
        if path == "/api/ui/events":
            from . import ui_api
            query = self._ui_query()
            try:
                limit = int((query.get("limit") or ["30"])[0])
            except ValueError:
                self._json({"error": "invalid limit"}, 400)
                return
            payload = ui_api.event_page(
                self.server.state,
                camera=(query.get("camera") or [None])[0],
                day=(query.get("day") or [None])[0],
                status=(query.get("status") or [None])[0],
                category=(query.get("category") or [None])[0],
                q=(query.get("q") or [None])[0],
                cursor=(query.get("cursor") or [None])[0],
                limit=limit,
                # 第 29 轮：排序由前端传，后端按 (t_start, event_id) 稳定排序。
                order=(query.get("order") or ["newest"])[0])
            if payload.get("reason") == "invalid_cursor":
                self._json({"error": "invalid cursor"}, 400)
                return
            self._json(payload)
            return
        if path == "/api/ui/coverage/at":
            query = self._ui_query()
            camera_id = (query.get("camera_id") or [""])[0]
            try:
                ts = float((query.get("ts") or ["0"])[0])
            except ValueError:
                ts = 0.0
            runtime = getattr(self.server.state, "runtime", None)
            db = getattr(self.server.state, "convergence_db", None)
            layers = []
            unavailable = []
            reasons = {}
            reason = ""
            report = None
            if runtime is not None and hasattr(runtime, "coverage_report_at"):
                # 七层完整口径：三层内存账 + 四个扩展层，含 unavailable/原因。
                try:
                    report = runtime.coverage_report_at(camera_id, ts)
                except Exception:  # noqa: BLE001
                    report = None
                    reason = "coverage_error"
            elif runtime is not None and hasattr(runtime, "coverage_at"):
                # 只带旧三层账的 runtime：layers 按旧契约取，扩展层靠下面
                # convergence_db 兜底判定。
                try:
                    layers = runtime.coverage_at(camera_id, ts)
                except Exception:  # noqa: BLE001
                    layers = []
                    reason = "coverage_error"
            else:
                reason = "runtime_unavailable"
            if report is not None:
                layers = report.get("layers") or []
                unavailable = report.get("layers_unavailable") or []
                reasons = report.get("layer_reasons") or {}
            elif reason != "coverage_error" and db:
                # runtime 缺席/未接扩展层时，DB 可判的层从 convergence_db
                # 现连补判（object_observation / material_sent /
                # conclusion_referenced）；source_frame 需要进程内帧环，
                # 由 coverage_layers_from_db 如实标 unavailable。
                try:
                    from .event_store import EventStore
                    from .nvr_runtime import coverage_layers_from_db
                    store = EventStore(db)
                    try:
                        db_layers, db_unavailable, db_reasons = \
                            coverage_layers_from_db(store, camera_id, ts)
                    finally:
                        store.close()
                    if isinstance(layers, list):
                        layers = layers + db_layers
                    unavailable = unavailable + db_unavailable
                    reasons.update(db_reasons)
                except Exception:  # noqa: BLE001
                    pass
            self._json({"camera_id": camera_id, "ts": ts,
                        "layers": layers,
                        "layers_unavailable": unavailable,
                        "layer_reasons": reasons,
                        "reason": reason})
            return
        if path.startswith("/api/ui/events/") and path.endswith(
                "/source_playback"):
            # 事件详情跳回原片所需状态（解法⑤「从事件跳回原片」）：
            # 分析事件→runs.source_state（available/missing/unreadable/
            # replaced）+ media_offset_s；实时事件→有无录像段。查不到
            # 如实 unknown，不给黑播放器假象。
            from .event_store import EventStore
            from .nvr_runtime import describe_analyze_run
            event_id = unquote(
                path[len("/api/ui/events/"):-len("/source_playback")])
            db = getattr(self.server.state, "convergence_db", None)
            store = EventStore(db) if db else None
            event = None
            if store is not None:
                try:
                    event = dict(store.get_event(event_id))
                except Exception:  # noqa: BLE001
                    event = None
            if event is None:
                self._json({"error": "event not found"}, 404)
                return
            run_id = (event.get("run_id")
                      if isinstance(event, dict) else None) or ""
            run_row = None
            if store is not None and run_id:
                try:
                    run_row = dict(store.get_run(run_id))
                except Exception:  # noqa: BLE001
                    run_row = None
            run_mode = (run_row.get("mode")
                        if isinstance(run_row, dict) else None)
            if run_mode == "analyze":
                desc = describe_analyze_run(run_row) or {}
                source_state = str(desc.get("source_state") or "")
                reason_kind = {
                    "missing": "source_missing",
                    "unreadable": "source_unreadable",
                    "replaced": "source_replaced",
                }.get(source_state, "recorded")
                # 事件级偏移（解法⑤深化）：该事件观察里最大的非空
                # media_offset_s。桌面定位优先级：event_media_offset_s
                # 优先，否则回退 run 级 watermark_offset_s。
                event_offset = None
                if store is not None:
                    try:
                        event_offset = store.max_event_media_offset_s(
                            event_id)
                    except Exception:  # noqa: BLE001
                        event_offset = None
                self._json({
                    "event_id": event_id,
                    "playback_available":
                        bool(desc.get("playback_available")),
                    "reason_kind": reason_kind,
                    "reason": desc.get("source_reason") or "",
                    "media_offset_s": run_row.get("watermark_offset_s"),
                    "event_media_offset_s": event_offset,
                    "has_event_offset": event_offset is not None,
                    "source_ref": desc.get("source_ref"),
                    "recording_intervals": [],
                })
                return
            recording_refs = []
            if store is not None:
                try:
                    recording_refs = list(
                        store.recording_refs_of(event_id) or [])
                except Exception:  # noqa: BLE001
                    recording_refs = []
            intervals = []
            for ref in recording_refs:
                ref = dict(ref)
                intervals.append(
                    {"offset_start_s": ref.get("offset_start_s"),
                     "offset_end_s": ref.get("offset_end_s"),
                     "url": "/api/convergence/recording/%s" % ref.get("ref_id")})
            has_recording = bool(intervals)
            self._json({
                "event_id": event_id,
                "playback_available": has_recording,
                "reason_kind": "recorded" if has_recording
                else "not_recorded",
                "reason": "" if has_recording else "not_recorded",
                "media_offset_s": None,
                "recording_intervals": intervals,
            })
            return
        if path.startswith("/api/ui/events/") and path.endswith("/links"):
            # 解法②「桌面能看出这一段是被合成了还是被拆开了」的最小只读
            # 查询面：列出该事件参与的全部可逆关联（双向），并逐条给出
            # process_segments.describe_split 的两端事件基本字段。
            # 只读——不写任何行、不改事件时间与编号、不重推通知；
            # 未接线 convergence_db 时如实空列表，事件不存在 404，
            # store 异常如实空列表，不伪造关联。
            from .event_store import EventStore
            from .process_segments import describe_split
            event_id = unquote(
                path[len("/api/ui/events/"):-len("/links")])
            if not event_id:
                self._json({"error": "event not found"}, 404)
                return
            db = getattr(self.server.state, "convergence_db", None)
            links = []
            described = []
            if db:
                store = None
                try:
                    store = EventStore(db)
                    if store.get_event(event_id) is None:
                        self._json({"error": "event not found"}, 404)
                        return
                    for row in store.list_event_links(event_id):
                        row = dict(row)
                        a_id = row.get("a_event_id")
                        b_id = row.get("b_event_id")
                        links.append({
                            "kind": row.get("kind"),
                            "reason": row.get("reason"),
                            "a_event_id": a_id,
                            "b_event_id": b_id,
                        })
                        described.append(describe_split(store, a_id, b_id))
                except Exception:  # noqa: BLE001
                    links = []
                    described = []
                finally:
                    if store is not None:
                        store.close()
            self._json({"event_id": event_id,
                        "links": links, "described": described})
            return
        if path == "/api/ui/analyze/source_frame":
            # 解法⑤「文件分析定位到 media_offset_s」的取帧面：桌面按
            # 事件级偏移（优先）或 run 级水印偏移，直接从原片取一帧核对
            # 现场。只读——不落任何新文件；失败分支由
            # _source_frame_payload 如实区分。
            query = self._ui_query()
            source_ref = (query.get("source_ref") or [""])[0]
            raw_offset = (query.get("offset_s") or [""])[0]
            try:
                offset_s = float(raw_offset)
            except (TypeError, ValueError):
                offset_s = None
            if (offset_s is None or not math.isfinite(offset_s)
                    or offset_s < 0):
                self._json({"error": "invalid offset_s"}, 400)
                return
            self._json(_source_frame_payload(source_ref, offset_s))
            return
        if path == "/api/ui/analyze/runs":
            query = self._ui_query()
            camera_id = (query.get("camera_id") or [""])[0]
            analyze_path = (query.get("path") or [""])[0]
            if not camera_id and analyze_path:
                # 桌面并排查询只持有源片路径：按同一身份算法换算相机号。
                from .nvr_runtime import analyze_run_identity
                try:
                    camera_id = analyze_run_identity(
                        analyze_path)["camera_id"]
                except Exception:  # noqa: BLE001
                    camera_id = ""
            db = getattr(self.server.state, "convergence_db", None)
            runs = []
            if db and camera_id:
                from .event_store import EventStore
                from .nvr_runtime import describe_analyze_run
                store = EventStore(db)
                for row in store.list_runs_by_camera(camera_id):
                    runs.append(describe_analyze_run(row))
            self._json({"camera_id": camera_id, "runs": runs})
            return
        if path == "/api/ui/observations/unattached":
            # 解法③「未归属在桌面可看」：迟到但对不上任何事件的观察按
            # 时间升序列出，供桌面人工核对。过滤与上限语义沿用
            # EventStore.list_unattached_observations；未接线
            # convergence_db 时如实空列表，不伪造观察。
            query = self._ui_query()
            camera_id = (query.get("camera_id") or [None])[0] or None
            raw_from = (query.get("from_ts") or [None])[0]
            raw_to = (query.get("to_ts") or [None])[0]
            try:
                from_ts = float(raw_from) if raw_from else None
                to_ts = float(raw_to) if raw_to else None
            except (TypeError, ValueError):
                self._json({"error": "invalid time filter"}, 400)
                return
            db = getattr(self.server.state, "convergence_db", None)
            rows = []
            if db:
                from .event_store import EventStore
                store = EventStore(db)
                try:
                    rows = store.list_unattached_observations(
                        camera_id=camera_id, from_ts=from_ts, to_ts=to_ts)
                except Exception:  # noqa: BLE001
                    self._json({"observations": [], "count": 0,
                                "reason": "observations_unavailable"}, 503)
                    return
                finally:
                    store.close()
            observations = []
            for row in rows:
                row = dict(row)
                observations.append({
                    "observation_id": row.get("observation_id"),
                    "camera_id": row.get("camera_id"),
                    "kind": row.get("kind"),
                    "observed_at": row.get("observed_at"),
                    "object_ref": row.get("object_ref"),
                    "media_offset_s": row.get("media_offset_s"),
                })
            self._json({"observations": observations,
                        "count": len(observations)})
            return
        if path == "/api/ui/materials/retrieval":
            # 解法④「被选帧丢掉后还能取回」的核对端点：材料池容量淘汰
            # 账（EventMaterialPool 进程内存账，无持久化）逐条回答"能不能
            # 取回、从哪取"。只读 isfile 探测，不解码视频——真正取帧由
            # source_frame / source_playback 承担。拿不到池/库时如实记
            # gaps，不把查不到说成没淘汰。
            query = self._ui_query()
            queried_event = (query.get("event_id") or [None])[0] or None
            queried_camera = (query.get("camera_id") or [None])[0] or None
            raw_limit = (query.get("limit") or ["200"])[0]
            try:
                limit = int(raw_limit)
            except (TypeError, ValueError):
                self._json({"error": "invalid limit"}, 400)
                return
            self._json(_materials_retrieval_payload(
                self.server.state, event_id=queried_event,
                camera_id=queried_camera, limit=limit))
            return
        if path.startswith("/api/ui/events/"):
            from . import ui_api
            event_id = unquote(path[len("/api/ui/events/"):])
            if not event_id or "/" in event_id:
                self._json({"error": "event not found"}, 404)
                return
            detail = ui_api.event_detail(self.server.state, event_id)
            if detail is None:
                self._json({"error": "event not found"}, 404)
                return
            self._json(detail)
            return
        if path == "/api/ui/attention":
            from . import ui_api
            query = self._ui_query()
            try:
                limit = int((query.get("limit") or ["3"])[0])
            except ValueError:
                limit = 3
            self._json({"events": ui_api.attention_events(
                self.server.state, limit=max(1, min(limit, 20)))})
            return
        if path == "/api/ui/cameras":
            from . import ui_api
            query = self._ui_query()
            try:
                rows = ui_api.camera_rows(
                    self.server.state,
                    day=(query.get("day") or [None])[0])
            except Exception as exc:  # noqa: BLE001
                # 兜底：绝不返回空响应（浏览器会显示 ERR_EMPTY_RESPONSE），
                # 也不伪装成空列表；给出可识别错误。只回类型名，不回路径。
                self._json({"ok": False,
                           "error": "cameras_unavailable",
                           "detail": type(exc).__name__,
                           "cameras": []}, 503)
                return
            if isinstance(rows, dict) and rows.get("ok") is False:
                self._json({**rows, "cameras": []}, 503)
                return
            if isinstance(rows, dict) and "cameras" in rows:
                rows = rows["cameras"]
            self._json({"cameras": rows})
            return
        if path == "/api/stream":
            self._serve_stream()
            return
        if path == "/api/capabilities":
            from .capabilities import probe
            venue = {}
            if getattr(self.server.state, "config_path", None):
                try:
                    from .config import load_venue
                    venue = load_venue(self.server.state.config_path)
                except Exception:  # noqa: BLE001
                    venue = {}
            self._json(probe(getattr(self.server.state, "convergence_db", None),
                            venue,
                            getattr(self.server.state, "access", None)))
            return
        if path == "/api/access":
            from .access import render_text as _render_access
            from .access import ROLE_CAPABILITIES
            _session = self._session()
            self._json({"session": _session,
                        "capabilities": sorted(
                            ROLE_CAPABILITIES.get(_session.get("role"), [])),
                        "summary": _render_access(_session)})
            return
        if path == "/api/audit":
            _sa, _oka = self._authorize("config", "read_audit", path)
            if not _oka:
                return
            from .audit import history
            query = parse_qs(self.path.split("?", 1)[1]) \
                if "?" in self.path else {}
            try:
                limit = int((query.get("limit") or ["100"])[0])
            except ValueError:
                self._json({"error": "invalid limit"}, 400)
                return
            limit = max(1, min(limit, 500))
            db = getattr(self.server.state, "convergence_db", None)
            self._json({"entries": history(db, limit=limit),
                        "limit": limit})
            return
        if path == "/api/config":
            _s6, _ok6 = self._authorize("config", "read_config", path)
            if not _ok6:
                return
            self._json(self._config_view())
            return
        if path == "/api/cameras":
            # 界面需要名称与状态（只给 id 时首页/设备页只能显示内部标识），
            # 因此在既有 id 列表上加字段；取不到运行时状态时退回 id 列表，
            # 绝不伪造"在线"。
            from . import ui_api
            try:
                rows = ui_api.camera_rows(self.server.state)
            except Exception:  # noqa: BLE001
                rows = []
            if not rows:
                rows = self.server.state.cameras()
            self._json({"cameras": rows})
            return
        if path.startswith("/api/environment/") and \
                "/baselines/" in path and path.endswith("/frame"):
            rest = path[len("/api/environment/"):]
            camera_id, tail = rest.split("/baselines/", 1)
            baseline_id = unquote(tail[:-len("/frame")])
            if not camera_id or "/" in camera_id or not baseline_id \
                    or "/" in baseline_id or "\\" in baseline_id:
                self._json({"error": "baseline not found"}, 404)
                return
            state_, content = self.server.state.read_baseline_frame(
                camera_id, baseline_id=baseline_id)
            if state_ != "available":
                self._json({"error": "baseline frame unavailable",
                            "state": state_}, 404)
                return
            self._jpeg(content)
            return
        if path.startswith("/api/environment/") and \
                path.endswith("/baseline/frame"):
            camera_id = unquote(
                path[len("/api/environment/"):-len("/baseline/frame")])
            if not camera_id or "/" in camera_id:
                self._json({"error": "camera not found"}, 404)
                return
            state_, content = self.server.state.read_baseline_frame(camera_id)
            if state_ != "available":
                self._json({"error": "baseline frame unavailable",
                            "state": state_}, 404)
                return
            self._jpeg(content)
            return
        if path.startswith("/api/environment/") and \
                path.endswith("/baselines"):
            camera_id = unquote(
                path[len("/api/environment/"):-len("/baselines")])
            if not camera_id or "/" in camera_id:
                self._json({"error": "camera not found"}, 404)
                return
            history = self.server.state.environment_baseline_history_v2(
                camera_id)
            if history is None:
                self._json({"error": "camera not found"}, 404)
                return
            self._json({"camera": camera_id, "baselines": history})
            return
        if path.startswith("/api/environment/"):
            camera_id = unquote(path[len("/api/environment/"):])
            status = self.server.state.environment_status(camera_id)
            if status is None:
                self._json({"error": "camera not found"}, 404)
                return
            # 工作包 A：基线状态随环境档案一并返回（零模型调用）
            status["baseline"] = self.server.state.environment_baseline(
                camera_id)
            self._json(status)
            return
        if path.startswith("/api/zones/"):
            camera_id = unquote(path[len("/api/zones/"):])
            config = self.server.state.zone_config(camera_id)
            if config is None:
                self._json({"error": "camera not found"}, 404)
                return
            self._json(config)
            return
        if path == "/api/snapshots":
            from . import ui_api
            query = self._ui_query()
            raw_ids = (query.get("ids") or [""])[0]
            ids = [item for item in raw_ids.split(",") if item.strip()]
            try:
                width = int((query.get("w") or ["640"])[0])
            except ValueError:
                width = 640
            self._json(ui_api.snapshots(self.server.state, ids=ids,
                                        width=max(160, min(width, 1920))))
            return
        if path.startswith("/api/frame/"):
            camera_id = unquote(path[len("/api/frame/"):])
            query = self._ui_query()
            try:
                width = int((query.get("w") or ["1280"])[0])
            except ValueError:
                width = 1280
            frame_state, content = self.server.state.read_frame(
                camera_id, max_width=max(160, min(width, 1920)))
            if frame_state == "unknown":
                self._json({"error": "camera not found", "state": frame_state},
                           404)
                return
            if frame_state in ("offline", "empty"):
                self._json({"error": "frame unavailable", "state": frame_state},
                           503)
                return
            if frame_state == "encode_failed":
                self._json({"error": "frame encode failed",
                            "state": frame_state}, 500)
                return
            self._jpeg(content)
            return
        if path == "/api/health":
            cams = [{"id": cid, "ratio": round(m.gate.last_ratio, 4)}
                    for cid, m in self.server.state.monitors.items()]
            if not cams:
                # 收敛运行时没有旧 Monitor：用运行时快照填充，否则前端
                # 显示“状态未知”而实际上相机在线（已实测）。
                runtime_state = getattr(self.server.state, "runtime", None)
                snapshot_fn = getattr(runtime_state, "snapshot", None)
                if callable(snapshot_fn):
                    try:
                        snap = snapshot_fn() or {}
                    except Exception:  # noqa: BLE001
                        snap = {}
                    # 只把**在线**相机放进基线列表：旧语义里 cameras 表示
                    # 正在出图的相机，离线相机不应改变基线形状。
                    cams = [{"id": row["camera"], "online": True,
                             "ratio": None}
                            for row in snap.get("cameras", [])
                            if isinstance(row, dict) and row.get("camera")
                            and row.get("online") is True]
            recording = (self.server.state.recorders.status()
                         if self.server.state.recorders is not None else [])
            payload = {"cameras": cams, "count": len(cams),
                       "recording": recording}
            # 值守接线后才附加逐相机运行/能力状态；未接线时保持既有形状，
            # 快照异常结构化降级，绝不让 health 端点 500。
            runtime = getattr(self.server.state, "runtime", None)
            if runtime is not None:
                try:
                    # 本机界面要真实路径才能认出"这是哪台机器的哪份配置"；
                    # 但同一 payload 会被复制诊断/导出带走。同时给两份：
                    # runtime（本机，含路径）与 runtime_public（脱敏）。
                    _raw_runtime = runtime.snapshot()
                    payload["runtime"] = _raw_runtime
                    from .public_diagnostics import redact_payload
                    payload["runtime_public"] = redact_payload(_raw_runtime)
                except Exception as exc:
                    payload["runtime"] = {
                        "state": "unavailable", "error": type(exc).__name__}
                # 清理确认 / 磁盘水位 / 唯一保留期来自同一份运行时快照：
                # 只读缓存，不在请求里扫盘；拿不到就跳过这些附加块。
                health_fn = getattr(runtime, "health_snapshot", None)
                if callable(health_fn):
                    try:
                        full_status = health_fn() or {}
                    except Exception as exc:  # noqa: BLE001
                        full_status = {"state": "unavailable",
                                       "error": type(exc).__name__}
                    maintenance = (full_status.get("maintenance")
                                   if isinstance(full_status, dict) else None)
                    if isinstance(maintenance, dict):
                        entry = dict(maintenance)
                        if "total_events" not in entry:
                            try:
                                store = getattr(runtime, "store", None)
                                conn = getattr(store, "conn", None)
                                if conn is not None:
                                    entry["total_events"] = int(conn.execute(
                                        "SELECT COUNT(*) FROM events"
                                    ).fetchone()[0])
                            except Exception:  # noqa: BLE001
                                entry["total_events"] = None
                        payload["maintenance"] = entry
                    usage = (full_status.get("storage_usage")
                             if isinstance(full_status, dict) else None)
                    if isinstance(usage, dict):
                        payload["storage_usage"] = usage
                    retention = (full_status.get("retention_days")
                                 if isinstance(full_status, dict) else None)
                    if isinstance(retention, dict):
                        payload["retention_days"] = retention
                # 云端失败细分：运行时的最近错误归成固定原因码，界面按码取
                # 文案（401/403、402、429、超时、断网各自不同）。
                try:
                    from .cloud_errors import classify as _classify_cloud
                    understanding = (payload.get("runtime") or {}).get(
                        "understanding") or {}
                    last_error = understanding.get("last_error") \
                        if isinstance(understanding, dict) else None
                    cloud_error = _classify_cloud(last_error) \
                        if last_error else None
                except Exception:  # noqa: BLE001
                    cloud_error = None
                payload["cloud_error"] = cloud_error
                payload["cloud_error_code"] = (cloud_error or {}).get("code")
                # 运行实例身份只在值守已接线时声明：未接线路径（既有 Linux
                # 兼容形状）顶层键集一字不动。值只含随机标识与 UTC 时间。
                instance_id = getattr(
                    self.server.state, "runtime_instance_id", None)
                started_at = getattr(self.server.state, "started_at", None)
                if isinstance(instance_id, str) and instance_id \
                        and isinstance(started_at, str) and started_at:
                    payload["runtime_instance"] = {
                        "runtime_instance_id": instance_id,
                        "started_at": started_at,
                    }
            configured = getattr(self.server.state, "understanding_enabled", None)
            if type(configured) is bool:
                payload["understanding_capability"] = {"configured": configured}
            # Linux L3：入口传入 state.health 时才附加 watchdog/资源快照；
            # 采样失败结构化降级，绝不让 health 端点 500 或阻断其他线程。
            health = getattr(self.server.state, "health", None)
            if health is not None:
                try:
                    payload["watchdog"] = health.snapshot(
                        include_resources=False)
                except Exception as exc:
                    payload["watchdog"] = {
                        "state": "unavailable", "error": type(exc).__name__}
                try:
                    payload["resources"] = health.resources.sample()
                except Exception as exc:
                    payload["resources"] = {
                        "state": "unavailable", "error": type(exc).__name__}
            # S2 慢系统：入口传入 state.slow_worker 时披露水位/计数/最近错误；
            # 快照异常结构化降级，绝不让 health 端点 500 或拖慢快路径。
            slow = getattr(self.server.state, "slow_worker", None)
            if slow is not None:
                try:
                    payload["slow"] = slow.snapshot()
                except Exception as exc:
                    payload["slow"] = {
                        "state": "unavailable", "error": type(exc).__name__}
            # 通知出口（可选）：入口配置了 notify 段才披露；快照异常降级。
            notify_hub = getattr(self.server.state, "notify_hub", None)
            if notify_hub is not None:
                try:
                    payload["notify"] = notify_hub.snapshot()
                except Exception as exc:
                    payload["notify"] = {
                        "state": "unavailable", "error": type(exc).__name__}
            # 补账待补数（工作包 B）：值守已启动 ≠ 积压已清零，如实披露
            backfill = getattr(self.server.state, "backfill", None)
            if backfill is not None:
                try:
                    payload["backfill"] = dict(backfill)
                except Exception as exc:
                    payload["backfill"] = {
                        "state": "unavailable", "error": type(exc).__name__}
            # 语义更新后台链（第一切片）：待处理/处理中/失败/最近错误如实显示
            semantic = getattr(self.server.state, "semantic", None)
            if semantic is not None and hasattr(semantic, "snapshot"):
                try:
                    payload["semantic"] = semantic.snapshot()
                except Exception as exc:
                    payload["semantic"] = {
                        "state": "unavailable", "error": type(exc).__name__}
            # L1 检测中间层（C-131 §4）：state.l1 非空时按检测配置组披露
            # snapshot；无 l1 属性或为空 → 响应保持现状（无 l1 键，既有契约
            # 一字不动）。snapshot 每次现调（线程安全只读）；异常结构化降级
            # 为固定码，绝不 500、绝不外泄路径/凭据/异常正文。
            # 归一化：snapshot 自带的逐相机字典让位为 per_camera，组级
            # cameras 恒为相机 id 列表——两种形状不再互相遮蔽。
            l1_groups = getattr(self.server.state, "l1", None)
            if l1_groups:
                try:
                    groups = []
                    for g in l1_groups:
                        snap = dict(g["pipeline"].snapshot())
                        per_camera = snap.pop("cameras", {})
                        snap["cameras"] = list(g["cameras"])
                        snap["per_camera"] = per_camera
                        groups.append(snap)
                    payload["l1"] = groups
                except Exception:
                    payload["l1"] = [{"error": "snapshot_unavailable"}]
            # 材料交接面（C-132 F7/F9）：state.materials 非空时披露 store
            # 快照；无 materials 属性或为空 → 响应无该键（既有契约一字不动）。
            # snapshot 每次请求现调（线程安全只读）；异常结构化降级为固定码，
            # 绝不 500、绝不外泄路径/凭据/异常正文。
            materials_store = getattr(self.server.state, "materials", None)
            if materials_store:
                try:
                    payload["materials"] = materials_store.snapshot()
                except Exception:
                    payload["materials"] = {"error": "materials_unavailable"}
            # L2 关系阶段（C-134）：显式开关启用时披露运行摘要（计数/状态/
            # 最近输出元数据）；裁图图像与模型路径绝不出健康面。未启用→
            # 无该键（既有契约一字不动）。
            l2_runtime = getattr(self.server.state, "l2", None)
            if l2_runtime is not None:
                try:
                    payload["l2"] = l2_runtime.snapshot()
                except Exception:
                    payload["l2"] = {"error": "l2_unavailable"}
            # 理解进展（C-138 §3/§6）：统一从 UnderstandingStore 冻结摘要
            # 生成——分支状态（完成/失败/淘汰/等待）+实际描述文本+最新融合
            # 版本；模型推断（calibrated=false）与画面确认分列标注。store
            # 优先取 state.understanding_store（入口接线），再退 runtime
            # 持有实例（state.l2.understanding_store，C-138 §5）。
            ustore = getattr(self.server.state, "understanding_store", None)
            if ustore is None and l2_runtime is not None:
                ustore = getattr(l2_runtime, "understanding_store", None)
            if ustore is not None and hasattr(ustore, "summary") \
                    and hasattr(ustore, "history"):
                try:
                    cams = [str(cam) for cam in
                            (getattr(l2_runtime, "camera_ids", None) or [])]
                    if not cams:
                        try:
                            cams = sorted(
                                ustore.snapshot().get("cameras", {}))
                        except Exception:
                            cams = []
                    block = {}
                    wb_state = self.server.state
                    for cam in cams:
                        summarized = ustore.summary(cam)
                        src = latest_source_fields(
                            ustore.history(cam, "l2"),
                            ustore.history(cam, "l3"))
                        # C-139 §5 + C-139-R2 D1：分支行来源增强 + 当前/历史
                        # 分列（当前身份只认 runtime 注册表权威值，绝不从
                        # 历史推断）+ 证据诚实判定（裁图未持久化 →
                        # evidence_available=False，页面显示「原始裁图尚未
                        # 保存」，绝不产生失效链接）。
                        # C141：三序位 evidence（裁图服务已接线时）+ B 的
                        # 身份感知 summary 优先（异常/缺失回退既有行为）。
                        view = enrich_understanding_view(
                            cam, ustore, summarized,
                            wb_state.evidence_available,
                            current_identity=authoritative_camera_identity(
                                wb_state, cam),
                            crop_service=getattr(
                                wb_state, "crop_service",
                                _CROP_SERVICE_NOT_WIRED),
                            summary_override=_identity_aware_summary(
                                wb_state, cam))
                        block[cam] = {
                            "summary": view["summary"],
                            "window_state": summarized.get("window_state"),
                            "counts": branch_counts(
                                summarized.get("branches") or []),
                            "branches": view["branches"],
                            "fusion": view["fusion"],
                            "fusion_history": view["fusion_history"],
                            "model_ref": src["model_ref"],
                            "calibrated": src["calibrated"],
                            "evidence_available": view["evidence_available"],
                            "current_identity": view["current_identity"]}
                    payload["understanding"] = block
                except Exception:
                    payload["understanding"] = {}
            elif l2_runtime is not None and \
                    hasattr(l2_runtime, "summary_line"):
                # 过渡兼容：尚未接 UnderstandingStore 的旧 runtime 保持
                # C-136 单行形状（页面 JS 两种形状都认）。
                try:
                    payload["understanding"] = {
                        cam: l2_runtime.summary_line(cam)
                        for cam in l2_runtime.camera_ids}
                except Exception:
                    payload["understanding"] = {}
            self._json(payload)
            return
        if path.startswith("/api/understanding/"):
            # C-138 §3/§6 + C-139 §5/R2 D1 + C-140 §3：按相机返回冻结摘要
            #（camera/summary/window_state/branches/fusion/fusion_history +
            # 分支行追溯增强/evidence_available/current_identity（权威注册
            # 表）+ l2/l3/l4 原始有界历史（无图像无路径）。
            camera_id = unquote(path[len("/api/understanding/"):])
            state = self.server.state
            ustore = getattr(state, "understanding_store", None)
            if ustore is None:
                l2_runtime = getattr(state, "l2", None)
                ustore = (getattr(l2_runtime, "understanding_store", None)
                          if l2_runtime is not None else None)
            if ustore is not None and hasattr(ustore, "summary") \
                    and hasattr(ustore, "history"):
                try:
                    summarized = ustore.summary(camera_id)
                except Exception:
                    self._json({"error": "history_unavailable"}, status=404)
                    return
                payload = dict(summarized)
                # C-139 §5 + C-139-R2 D1/D2：分支行来源增强 + 当前/历史分列
                #（current_identity 只认 runtime 注册表权威值，绝不从历史
                # 推断；旧 fallback 原因不附着到后续成功窗口；frame_refs
                # 从 l4 原始记录回放；enrich 内部对 evidence 判定做异常降级）。
                # C141：三序位 evidence（裁图服务已接线时）+ B 的身份感知
                # summary 优先（异常/缺失回退既有行为）。
                view = enrich_understanding_view(
                    camera_id, ustore, summarized, state.evidence_available,
                    current_identity=authoritative_camera_identity(
                        state, camera_id),
                    crop_service=getattr(state, "crop_service",
                                         _CROP_SERVICE_NOT_WIRED),
                    summary_override=_identity_aware_summary(state,
                                                             camera_id))
                payload["summary"] = view["summary"]
                payload["branches"] = view["branches"]
                payload["fusion"] = view["fusion"]
                # C-140 §3：融合版本历史分列（每条带 run/config 短码与
                # is_current——当前身份版本留当前区，历史版本标「历史」）。
                payload["fusion_history"] = view["fusion_history"]
                payload["evidence_available"] = view["evidence_available"]
                payload["current_identity"] = view["current_identity"]
                for kind in ("l2", "l3", "l4"):
                    try:
                        payload[kind] = ustore.history(camera_id, kind)
                    except Exception:
                        payload[kind] = []
                self._json(payload)
                return
            # 过渡兼容：未接 UnderstandingStore 的旧 runtime 保持 C-136 形状
            l2_runtime = getattr(self.server.state, "l2", None)
            if l2_runtime is None or not hasattr(l2_runtime, "history"):
                self._json({"error": "l2_unavailable"}, status=404)
                return
            try:
                history = l2_runtime.history(camera_id)
            except Exception:
                self._json({"error": "history_unavailable"}, status=404)
                return
            summary = ""
            if hasattr(l2_runtime, "summary_line"):
                summary = l2_runtime.summary_line(camera_id)
            self._json({"camera": camera_id, "summary": summary,
                        "l2": history.get("l2", []),
                        "l3": history.get("l3", []),
                        "l4": history.get("l4", [])})
            return
        if path == "/api/stats":
            cams = [monitor.stats() for monitor in
                    self.server.state.monitors.values()]
            self._json({"cameras": cams, "count": len(cams)})
            return
        if path == "/api/review":
            conn = self.server.state._conn()
            try:
                rows = conn.execute(
                    "SELECT review_id,camera,t_start,t_last,t_end,end_reason,"
                    " severity,reviewed,object_ids,semantic_event_ids,payload"
                    " FROM review_segments ORDER BY t_start DESC LIMIT 100"
                ).fetchall()
            except sqlite3.Error:
                # 与 /api/events 同款兜底：旧库为空或未初始化时表不存在，
                # 返回空列表+诚实标记，不让连接被异常打断（实测会
                # RemoteDisconnected，前端表现为“中断”）。
                conn.close()
                self._json({"segments": [], "legacy_unavailable": True})
                return
            conn.close()
            segments = []
            for row in rows:
                item = dict(row)
                for field, fallback in (("object_ids", []),
                                        ("semantic_event_ids", []),
                                        ("payload", {})):
                    try:
                        item[field] = json.loads(item[field] or "null")
                    except (TypeError, ValueError):
                        item[field] = fallback
                    if item[field] is None:
                        item[field] = fallback
                segments.append(item)
            self._json({"segments": segments})
            return
        if path == "/api/v2/events":
            query = parse_qs(self.path.split("?", 1)[1]) \
                if "?" in self.path else {}
            camera = (query.get("camera") or [None])[0]
            event_state = (query.get("state") or [None])[0]
            try:
                limit = int((query.get("limit") or ["50"])[0])
            except ValueError:
                limit = 50
            try:
                payload = self.server.state.list_event_facts_v2(
                    camera=camera, state=event_state, limit=limit)
            except Exception:
                self._json({"error": "events unavailable"}, 503)
                return
            self._json(payload)
            return
        if path.startswith("/api/v2/events/"):
            event_id = unquote(path[len("/api/v2/events/"):])
            if not event_id or "/" in event_id:
                self._json({"error": "event not found"}, 404)
                return
            try:
                detail = self.server.state.event_fact_detail(event_id)
            except Exception:
                self._json({"error": "events unavailable"}, 503)
                return
            if detail is None:
                self._json({"error": "event not found"}, 404)
                return
            self._json(detail)
            return
        if path == "/api/v2/notifications":
            query = parse_qs(self.path.split("?", 1)[1]) \
                if "?" in self.path else {}
            try:
                limit = int((query.get("limit") or ["20"])[0])
            except ValueError:
                limit = 20
            cursor = (query.get("cursor") or [None])[0]
            kind = (query.get("kind") or ["initial_fact"])[0]
            if kind not in ("initial_fact", "semantic_update"):
                self._json({"error": "invalid kind"}, 400)
                return
            try:
                payload = self.server.state.list_initial_notifications_v2(
                    limit=limit, cursor=cursor, kind=kind)
            except ValueError:
                self._json({"error": "invalid cursor"}, 400)
                return
            except Exception:
                self._json({"error": "notifications unavailable"}, 503)
                return
            self._json(payload)
            return
        if path == "/api/experience":
            _se, _oke = self._authorize("events", "read_experience", path)
            if not _oke:
                return
            from .event_store import EventStore
            query = parse_qs(self.path.split("?", 1)[1]) \
                if "?" in self.path else {}
            camera = (query.get("camera") or [None])[0]
            db = getattr(self.server.state, "convergence_db", None)
            entries = []
            if db and os.path.isfile(str(db)):
                store = EventStore(str(db))
                try:
                    entries = store.list_patterns(camera_id=camera)
                except Exception:
                    entries = []
                finally:
                    store.close()
            self._json({"entries": entries, "camera": camera,
                        "count": len(entries)})
            return
        if path == "/api/venue/facts":
            from .venue_facts import list_facts
            _sf, _okf = self._authorize("events", "read_facts", path)
            if not _okf:
                return
            query = parse_qs(self.path.split("?", 1)[1]) \
                if "?" in self.path else {}
            camera = (query.get("camera") or [None])[0]
            db = getattr(self.server.state, "convergence_db", None)
            try:
                self._json({"facts": list_facts(db, camera_id=camera),
                            "camera": camera})
            except Exception:
                self._json({"facts": [], "error": "facts_unavailable"}, 503)
            return
        if path == "/api/models":
            # 换模型面板的数据源：与 CLI 共用 model_registry，避免两边各说一套。
            _sm, _okm = self._authorize("config", "read_models", path)
            if not _okm:
                return
            from .model_panel import catalog_view
            venue = self._venue_for_models()
            try:
                self._json(catalog_view(venue))
            except Exception:  # noqa: BLE001
                self._json({"schema": "scam.models/v1", "models": [],
                            "error": "models_unavailable"}, 503)
            return
        if path == "/api/models/job":
            _sj, _okj = self._authorize("config", "read_model_job", path)
            if not _okj:
                return
            from .model_panel import job_status
            query = parse_qs(self.path.split("?", 1)[1]) \
                if "?" in self.path else {}
            job_id = (query.get("id") or [None])[0]
            if not job_id:
                self._json({"error": "id required"}, 400)
                return
            job = job_status(job_id)
            if job is None:
                self._json({"error": "job not found"}, 404)
                return
            self._json({"job": job})
            return
        if path == "/api/baseline":
            from .attention_baseline import deviation, profile
            query = parse_qs(self.path.split("?", 1)[1]) \
                if "?" in self.path else {}
            db = getattr(self.server.state, "convergence_db", None)
            camera = (query.get("camera") or [None])[0]
            try:
                window_min = float((query.get("window_min") or ["60"])[0])
            except ValueError:
                self._json({"error": "invalid window_min"}, 400)
                return
            try:
                learned = profile(db, camera=camera)
                self._json({"profile": learned,
                            "deviation": deviation(db, camera=camera,
                                                  window_min=window_min,
                                                  learned=learned)})
            except Exception:
                self._json({"available": False,
                            "reason": "baseline_unavailable"}, 503)
            return
        if path == "/api/reports/daily":
            from .daily_report import build
            query = parse_qs(self.path.split("?", 1)[1]) \
                if "?" in self.path else {}
            db = getattr(self.server.state, "convergence_db", None)
            try:
                hours = float((query.get("hours") or ["24"])[0])
            except ValueError:
                self._json({"error": "invalid hours"}, 400)
                return
            camera = (query.get("camera") or [None])[0]
            import time as _time
            until = _time.time()
            since = until - max(0.1, hours) * 3600.0
            try:
                self._json(build(db, since=since, until=until,
                                 camera=camera))
            except Exception:
                self._json({"available": False,
                            "problems": ["report_unavailable"]}, 503)
            return
        if path == "/api/stats/layers":
            db = getattr(self.server.state, "convergence_db", None)
            try:
                from .layer_metrics import collect
                self._json(collect(db))
            except Exception:
                self._json({"available": False,
                            "problems": ["metrics_unavailable"]}, 503)
            return
        if path == "/api/convergence/search":
            _s1, _ok1 = self._authorize("events", "search_events", path)
            if not _ok1:
                return
            query = parse_qs(self.path.split("?", 1)[1]) \
                if "?" in self.path else {}
            text = (query.get("q") or [""])[0]
            camera = (query.get("camera") or [None])[0]
            try:
                limit = int((query.get("limit") or ["50"])[0])
            except ValueError:
                self._json({"error": "invalid limit"}, 400)
                return
            limit = max(1, min(limit, 200))
            since = until = None
            try:
                if query.get("since"):
                    since = float(query["since"][0])
                if query.get("until"):
                    until = float(query["until"][0])
            except ValueError:
                self._json({"error": "invalid time range"}, 400)
                return
            posture = (query.get("posture") or [None])[0]
            people_min = None
            try:
                if query.get("people_min"):
                    people_min = int(query["people_min"][0])
            except ValueError:
                self._json({"error": "invalid people_min"}, 400)
                return
            try:
                payload = self.server.state.search_convergence_events(
                    text, camera=camera, limit=limit, since=since, until=until,
                    posture=posture, people_min=people_min)
            except Exception:
                self._json({"error": "search unavailable"}, 503)
                return
            self._json(payload)
            return
        if path == "/api/convergence/events":
            _s2, _ok2 = self._authorize("events", "list_events", path)
            if not _ok2:
                return
            query = parse_qs(self.path.split("?", 1)[1]) \
                if "?" in self.path else {}
            camera = (query.get("camera") or [None])[0]
            state_filter = (query.get("state") or [None])[0]
            try:
                limit = int((query.get("limit") or ["50"])[0])
            except ValueError:
                self._json({"error": "invalid limit"}, 400)
                return
            try:
                payload = self.server.state.convergence_events(
                    camera=camera, state=state_filter, limit=limit)
            except Exception:
                self._json({"error": "convergence unavailable"}, 503)
                return
            self._json(payload)
            return
        if path.startswith("/api/convergence/evidence/"):
            _s3, _ok3 = self._authorize("evidence", "read_evidence", path)
            if not _ok3:
                return
            evidence_id = unquote(path[len("/api/convergence/evidence/"):])
            if not evidence_id or "/" in evidence_id:
                self._json({"error": "evidence not found"}, 404)
                return
            try:
                state, content = self.server.state.read_convergence_evidence(
                    evidence_id)
            except Exception:
                self._json({"error": "evidence unavailable"}, 503)
                return
            if content is None:
                self._json({"error": "evidence unavailable",
                            "state": state}, 404)
                return
            # 证据可能是帧/裁图（JPEG）或切片（MP4）：按魔数分发，
            # 不把 MP4 当 JPEG 发出去（浏览器会静默失败）。
            if content[:4] == b"\x00\x00\x00" or content[4:8] == b"ftyp":
                self._video(content)
            else:
                self._jpeg(content)
            return
        if path.startswith("/api/convergence/recording/"):
            _s5, _ok5 = self._authorize("evidence", "read_recording", path)
            if not _ok5:
                return
            ref_id = unquote(path[len("/api/convergence/recording/"):])
            if not ref_id or "/" in ref_id:
                self._json({"error": "recording not found"}, 404)
                return
            try:
                full, reason = self.server.state.convergence_recording_file(
                    ref_id)
            except Exception:
                self._json({"error": "recording unavailable"}, 503)
                return
            if full is None:
                self._json({"error": "recording unavailable",
                            "state": reason}, 404)
                return
            self._video_file(full)
            return
        if path.startswith("/api/convergence/events/"):
            _s4, _ok4 = self._authorize("events", "event_detail", path)
            if not _ok4:
                return
            event_id = unquote(path[len("/api/convergence/events/"):])
            if not event_id or "/" in event_id:
                self._json({"error": "event not found"}, 404)
                return
            try:
                detail = self.server.state.convergence_event_detail(event_id)
            except Exception:
                self._json({"error": "convergence unavailable"}, 503)
                return
            if detail is None:
                self._json({"error": "event not found"}, 404)
                return
            self._json(detail)
            return
        if path == "/api/events":
            conn = self.server.state._conn()
            try:
                rows = conn.execute(
                    "SELECT semantic_event_id AS event_id,camera,review_id,"
                    "object_id, t_start,t_last,t_end,end_reason,state,cls,conf,"
                    "zone_id,template, short_name,detail,rationale,evidence_state,"
                    " (SELECT asset_id FROM evidence_assets"
                    "  WHERE owner_type='semantic_event'"
                    "  AND owner_id=semantic_events.semantic_event_id"
                    "  AND kind='clean_best_frame' LIMIT 1) AS best_frame_asset_id"
                    " FROM semantic_events ORDER BY t_start DESC LIMIT 100"
                ).fetchall()
            except sqlite3.Error:
                # 旧库为空或未初始化时表不存在：返回空列表，不让连接被
                # 异常打断（实测会 RemoteDisconnected，前端表现为“中断”）。
                conn.close()
                self._json({"events": [], "legacy_unavailable": True})
                return
            conn.close()
            self._json({"events": [dict(r) for r in rows]})
            return
        if path.startswith("/api/events/"):
            event_id = unquote(path[len("/api/events/"):])
            if not event_id or "/" in event_id:
                self._json({"error": "event not found"}, 404)
                return
            detail = self.server.state.event_detail(event_id)
            if detail is None:
                self._json({"error": "event not found"}, 404)
                return
            self._json(detail)
            return
        if path.startswith("/api/evidence/"):
            asset_id = unquote(path[len("/api/evidence/"):])
            if not asset_id or "/" in asset_id:
                self._json({"error": "evidence not found"}, 404)
                return
            state, content = self.server.state.read_evidence(asset_id)
            if state in ("unknown", "missing", "unsupported"):
                self._json({"error": "evidence not found", "state": state}, 404)
                return
            if state == "corrupt":
                self._json({"error": "evidence corrupt", "state": state}, 422)
                return
            self._jpeg(content)
            return
        if path.startswith("/api/recordings/"):
            _s5, _ok5 = self._authorize("evidence", "read_recording", path)
            if not _ok5:
                return
            asset_id = unquote(path[len("/api/recordings/"):])
            if not asset_id or "/" in asset_id:
                self._json({"error": "recording not found"}, 404)
                return
            state_, content = self.server.state.read_recording(asset_id)
            if state_ in ("unknown", "missing", "unsupported"):
                self._json({"error": "recording not found",
                            "state": state_}, 404)
                return
            if state_ == "corrupt":
                self._json({"error": "recording corrupt", "state": state_},
                           422)
                return
            self._video(content)
            return
        if path.startswith("/api/crops/"):
            # C141：独立裁图资产接口——只收 asset_id（64 hex）+ camera，
            # 绝不收磁盘路径。顺序：格式 → 相机存在 → 服务可用 → 关联校验
            #（该 asset_id 注册在该 camera 名下；只知哈希不等于可读）→
            # 经 crop_service.read 验证读取 → C141-R1 修阻塞 3：归档
            # metadata.provenance ↔ 索引条目 ↔ 查询相机三方身份复核
            #（不一致/缺失 → 固定 404 码 asset_identity_mismatch /
            # asset_incomplete，绝不输出路径、绝不泄露差异细节）。
            # 未注册/他相机资产与不存在资产同一 404 固定码（不泄露存在性
            # 差异）；失败一律结构化 JSON 固定码，零路径/凭据/异常正文。
            # 既有 /api/evidence、frame、recordings 语义一字不动。
            asset_id = unquote(path[len("/api/crops/"):])
            query = parse_qs(self.path.split("?", 1)[1]) \
                if "?" in self.path else {}
            camera_id = (query.get("camera") or [""])[0]
            wb_state = self.server.state
            if not ASSET_ID_RE.match(asset_id or ""):
                self._json({"error": "invalid_asset",
                            "code": "invalid_asset"}, 404)
                return
            if not CAMERA_ID_RE.match(camera_id or "") or (
                    camera_id not in wb_state.monitors
                    and not any(str(cam.get("id")) == camera_id
                                for cam in wb_state.cameras())):
                self._json({"error": "camera not found",
                            "code": "unknown_camera"}, 404)
                return
            crop_service = getattr(wb_state, "crop_service", None)
            if crop_service is None:
                self._json({"error": "crop_service_unavailable",
                            "code": "crop_service_unavailable"}, 503)
                return
            try:
                hits = crop_service.find(camera_id, {"asset_id": asset_id},
                                         limit=1)
            except Exception:
                self._json({"error": "crop_service_unavailable",
                            "code": "crop_service_unavailable"}, 503)
                return
            if not hits:
                self._json({"error": "asset_not_found",
                            "code": "asset_not_found"}, 404)
                return
            try:
                record = crop_service.read(asset_id)
            except Exception as exc:
                if getattr(exc, "code", None) in ("missing", "corrupt",
                                                  "invalid_id"):
                    self._json({"error": "asset_unreadable",
                                "code": "asset_unreadable"}, 410)
                    return
                self._json({"error": "crop_read_failed",
                            "code": "crop_read_failed"}, 500)
                return
            png = record.get("png") if isinstance(record, dict) else None
            if not isinstance(png, (bytes, bytearray)) or not png:
                self._json({"error": "asset_unreadable",
                            "code": "asset_unreadable"}, 410)
                return
            # C141-R1 修阻塞 3：只信 hits 不够——归档 provenance、索引
            # 条目与查询相机三方身份一致才出图（防错归属/毒索引借出资产）。
            metadata = record.get("metadata") \
                if isinstance(record, dict) else None
            provenance = (metadata.get("provenance")
                          if isinstance(metadata, dict) else None)
            verdict = _crop_identity_verdict(provenance, hits[0], camera_id)
            if verdict is not None:
                self._json({"error": verdict, "code": verdict}, 404)
                return
            self._png(bytes(png))
            return
        if path == "/api/patterns":
            conn = self.server.state._conn()
            try:
                rows = conn.execute(
                    "SELECT pattern_id, name, detail, state, count, version"
                    " FROM patterns ORDER BY count DESC").fetchall()
            except sqlite3.Error:
                # 与 /api/events 同款兜底：旧库为空或未初始化时表不存在，
                # 返回空列表+诚实标记，不让连接被异常打断（实测会
                # RemoteDisconnected，前端表现为“中断”）。
                conn.close()
                self._json({"patterns": [], "legacy_unavailable": True})
                return
            conn.close()
            self._json({"patterns": [dict(r) for r in rows]})
            return
        self.send_error(404)

    def _venue_for_models(self):
        """读当前场所档案；读不到就返回空字典（面板如实显示“未配置”）。"""
        state = self.server.state
        path = getattr(state, "config_path", None)
        if not path or not os.path.isfile(str(path)):
            return {}
        try:
            with open(path, encoding="utf-8-sig") as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return {}

    def _config_view(self):
        """当前理解配置的只读视图；不含任何密钥内容。"""
        state = self.server.state
        path = getattr(state, "config_path", None)
        if not path or not os.path.isfile(path):
            self._json({"ok": False, "reason": "配置不可用"})
            return
        try:
            with open(path, encoding="utf-8-sig") as handle:
                venue = json.load(handle)
        except (OSError, ValueError):
            self._json({"ok": False, "reason": "配置读取失败"})
            return
        from .l3_availability import local_understanding_availability
        from .setup_wizard import l3_view
        available, reason = local_understanding_availability()
        self._json({"ok": True, "l3": l3_view(venue),
                    "local_understanding": {"available": available,
                                            "reason": reason}})

    def _save_config(self, body):
        """保存理解配置：校验 → 原子替换并备份 → 提示需重启生效。

        为什么提示重启：运行中的理解链已经用旧配置构建好了，
        热改会留下"界面显示新配置、实际跑旧配置"的假象。
        """
        state = self.server.state
        path = getattr(state, "config_path", None)
        if not path or not os.path.isfile(path):
            self._json({"ok": False, "reason": "配置不可用"}, 400)
            return
        if not isinstance(body, dict):
            self._json({"ok": False, "reason": "请求必须是对象"}, 400)
            return
        patch = body.get("l3") if "l3" in body else body
        try:
            with open(path, encoding="utf-8-sig") as handle:
                venue = json.load(handle)
            cameras = [c for c in (venue.get("cameras") or [])
                       if c.get("enabled", True)]
            camera_id = cameras[0].get("id") if cameras else None
            from .setup_wizard import SetupRejected, apply_l3_update
            from .setup_wizard import write_config_atomic
            updated = apply_l3_update(venue, patch, camera_id=camera_id)
            write_config_atomic(path, updated, overwrite=True)
        except SetupRejected as exc:
            self._json({"ok": False, "reason": str(exc)}, 400)
            return
        except (OSError, ValueError, RuntimeError):
            self._json({"ok": False, "reason": "保存失败，请重试"}, 400)
            return
        except Exception:  # noqa: BLE001
            self._json({"ok": False, "reason": "保存失败，请重试"}, 400)
            return
        self._json({"ok": True, "restart_required": True})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length)) if length else {}
        except Exception:
            self._json({"error": "invalid json"}, 400)
            return
        if path == "/api/ui/analyze/reanalyze":
            # 显式重跑（解法⑤）：force_new_run=True 开新运行，旧运行
            # 保留可并排。同步执行：长视频会占用该请求直到完成（桌面
            # 侧应以工作线程调用）。回环约束沿用。
            body_path = str((body or {}).get("path") or "")
            camera_id = (body or {}).get("camera_id") or None
            if not body_path:
                self._json({"error": "path required"}, 400)
                return
            config_path = getattr(self.server.state, "config_path", None)
            venue = {}
            if config_path and os.path.isfile(config_path):
                from .config import load_venue
                try:
                    venue = load_venue(config_path) or {}
                except Exception:  # noqa: BLE001
                    venue = {}
            from .nvr_runtime import analyze_file
            db = getattr(self.server.state, "convergence_db", None)
            if not db:
                self._json({"error": "event database unavailable"}, 503)
                return
            result = analyze_file(
                venue or {}, body_path, event_db=db, camera_id=camera_id,
                force_new_run=True)
            self._json(result)
            return
        if path == "/api/ui/cameras/create":
            from . import ui_api
            payload, status = ui_api.create_camera(self.server.state, body)
            # 相机热加载第二片：写入档案成功后按 runtime 原语择路——
            # 可热加 → 完整配置项入队 add，响应加 hot_reload="queued"；
            # 不可热加（runtime 缺席/缺原语/配置读不到）→ "restart_required"
            # 且不入队。既有响应字段零改动，只增 hot_reload 键。
            if status == 200 and isinstance(payload, dict) \
                    and payload.get("ok") is True:
                payload = dict(payload)
                camera_id = str((payload.get("camera") or {}).get("id") or "")
                entry = _configured_camera_entry(self.server.state, camera_id)
                payload["hot_reload"] = _camera_hot_reload_enqueue(
                    self.server.state, camera_id, "add", camera=entry) \
                    if entry is not None else "restart_required"
            self._json(payload, status)
            return
        if path == "/api/ui/cameras/update":
            from . import ui_api
            payload, status = ui_api.update_camera(self.server.state, body)
            # enabled=false → 仅 remove（停用不必重装）；其余（改名 /
            # enabled 切回 true / 录像开关）→ remove+add 成对，让运行时
            # 与档案保持一致。响应同样只增 hot_reload 键。
            if status == 200 and isinstance(payload, dict) \
                    and payload.get("ok") is True:
                payload = dict(payload)
                camera_id = str((body or {}).get("id") or "")
                if (body or {}).get("enabled") is False:
                    payload["hot_reload"] = _camera_hot_reload_enqueue(
                        self.server.state, camera_id, "remove")
                else:
                    entry = _configured_camera_entry(self.server.state,
                                                     camera_id)
                    payload["hot_reload"] = _camera_hot_reload_enqueue(
                        self.server.state, camera_id, "update", camera=entry) \
                        if entry is not None else "restart_required"
            self._json(payload, status)
            return
        if path == "/api/ui/cameras/delete":
            from . import ui_api
            payload, status = ui_api.delete_camera(self.server.state, body)
            # 删除：先入队 remove（若 runtime 可用），运行时摘除与档案
            # 删除同一请求内完成排队；响应只增 hot_reload 键。
            if status == 200 and isinstance(payload, dict) \
                    and payload.get("ok") is True:
                payload = dict(payload)
                payload["hot_reload"] = _camera_hot_reload_enqueue(
                    self.server.state, str((body or {}).get("id") or ""),
                    "remove")
            self._json(payload, status)
            return
        if path == "/api/ui/cameras/test":
            from . import ui_api
            source_kind = str((body or {}).get("source_kind") or "rtsp")
            source = str((body or {}).get("source") or "")
            if source_kind not in ui_api.SOURCE_KINDS:
                self._json({"ok": False, "reasons": ["unsupported"]}, 400)
                return
            try:
                probe_fn = getattr(self.server.state, "probe_camera", None)
                if callable(probe_fn):
                    result = probe_fn(source_kind, source)
                else:
                    from .camera_probe import probe_camera
                    result = probe_camera(source_kind, source)
            except Exception:  # noqa: BLE001
                result = {"ok": False, "reasons": ["unreachable"]}
            self._json(result)
            return
        if path == "/api/ui/settings":
            from . import ui_api
            payload, status = ui_api.save_settings(self.server.state, body)
            self._json(payload, status)
            return
        if path == "/api/ui/storage/cleanup":
            from . import ui_api
            payload, status = ui_api.cleanup_storage(self.server.state, body)
            self._json(payload, status)
            return
        if path == "/api/ui/storage/cleanup/confirm":
            from . import ui_api
            payload, status = ui_api.confirm_cleanup(self.server.state, body)
            self._json(payload, status)
            return
        if path == "/api/ui/open-data-dir":
            from . import ui_api
            self._json(ui_api.open_data_dir(self.server.state))
            return
        if path == "/api/ui/rules":
            from . import ui_api
            if (body or {}).get("action") == "delete":
                payload, status = ui_api.delete_rule(self.server.state, body)
            else:
                payload, status = ui_api.save_rule(self.server.state, body)
            self._json(payload, status)
            return
        if path == "/api/experience":
            _sx, _okx = self._authorize("config", "delete_experience", path)
            if not _okx:
                return
            if not isinstance(body, dict):
                self._json({"error": "invalid_request"}, 400)
                return
            pattern_key = body.get("pattern_key")
            if not isinstance(pattern_key, str) or not pattern_key:
                self._json({"error": "pattern_key required"}, 400)
                return
            from .event_store import EventStore
            db = getattr(self.server.state, "convergence_db", None)
            removed = False
            if db and os.path.isfile(str(db)):
                store = EventStore(str(db))
                try:
                    removed = store.delete_pattern(pattern_key)
                except Exception:
                    removed = False
                finally:
                    store.close()
            # 撤销要留痕：谁撤掉了哪条经验。
            self._audit(self._session(), "delete_experience",
                        pattern_key, "ok" if removed else "missing")
            self._json({"ok": bool(removed), "removed": bool(removed)})
            return
        if path == "/api/venue/facts":
            _sw, _okw = self._authorize("config", "write_facts", path)
            if not _okw:
                return
            if not isinstance(body, dict):
                self._json({"error": "invalid_request"}, 400)
                return
            from .venue_facts import add, delete
            db = getattr(self.server.state, "convergence_db", None)
            action = body.get("action") or "add"
            try:
                if action == "delete":
                    removed = delete(db, body.get("fact_id"))
                    self._json({"ok": bool(removed), "removed": bool(removed)})
                    return
                fact_id = add(db, key=body.get("key"), value=body.get("value"),
                              camera_id=body.get("camera_id"),
                              source=body.get("source") or "owner",
                              ttl_days=body.get("ttl_days"))
                self._json({"ok": True, "fact_id": fact_id})
            except ValueError as exc:
                self._json({"ok": False, "reason": str(exc)}, 400)
            except Exception:
                self._json({"ok": False, "reason": "facts_unavailable"}, 503)
            return
        if path == "/api/config":
            _s7, _ok7 = self._authorize("config", "write_config", path)
            if not _ok7:
                return
            self._save_config(body)
            return
        if path == "/api/models/pull":
            _sp, _okp = self._authorize("config", "pull_model", path)
            if not _okp:
                return
            if not isinstance(body, dict):
                self._json({"ok": False, "reason": "请求必须是对象"}, 400)
                return
            name = body.get("name")
            if not isinstance(name, str) or not name.strip():
                self._json({"ok": False, "reason": "缺少模型名"}, 400)
                return
            from . import model_jobs
            from .model_panel import pull
            try:
                job = pull(name.strip(), revision=body.get("revision"))
            except model_jobs.JobBusy as exc:
                self._json({"ok": False, "reason": str(exc)}, 409)
                return
            except KeyError as exc:
                self._json({"ok": False, "reason": str(exc)}, 400)
                return
            except ValueError as exc:
                self._json({"ok": False, "reason": str(exc)}, 400)
                return
            self._json({"ok": True, "job": job})
            return
        if path == "/api/models/verify":
            _sv, _okv = self._authorize("config", "verify_model", path)
            if not _okv:
                return
            if not isinstance(body, dict):
                self._json({"ok": False, "reason": "请求必须是对象"}, 400)
                return
            name = body.get("name")
            if not isinstance(name, str) or not name.strip():
                self._json({"ok": False, "reason": "缺少模型名"}, 400)
                return
            from . import model_jobs
            from .model_panel import verify
            try:
                job = verify(name.strip())
            except model_jobs.JobBusy as exc:
                self._json({"ok": False, "reason": str(exc)}, 409)
                return
            except KeyError as exc:
                self._json({"ok": False, "reason": str(exc)}, 400)
                return
            except ValueError as exc:
                self._json({"ok": False, "reason": str(exc)}, 400)
                return
            self._json({"ok": True, "job": job})
            return
        if path == "/api/models/select":
            _ss, _oks = self._authorize("config", "select_model", path)
            if not _oks:
                return
            if not isinstance(body, dict):
                self._json({"ok": False, "reason": "请求必须是对象"}, 400)
                return
            name = body.get("name")
            if not isinstance(name, str) or not name.strip():
                self._json({"ok": False, "reason": "缺少模型名"}, 400)
                return
            from .model_registry import (UnknownModel, entry, install_dir,
                                         is_installed)
            try:
                item = entry(name.strip())
                # 界面已按类型禁用“选用”，后端必须同口径拒绝：
                # 把检测模型写进理解配置会让值守起不来，而界面看着像成功。
                if item.get("kind") != "vlm":
                    self._json({"ok": False,
                                "reason": "只有理解模型（看图说话）可以选为理解后端"
                                          "；该模型类型是 %s" % (item.get("kind"),)},
                               400)
                    return
                if not is_installed(name.strip()):
                    self._json({"ok": False,
                                "reason": "模型尚未安装：先下载再选用"}, 400)
                    return
                target = str(install_dir(name.strip()))
            except UnknownModel as exc:
                self._json({"ok": False, "reason": str(exc)}, 400)
                return
            self._save_config({"l3": {"enabled": True, "provider": "local",
                                      "model_path": target}})
            return
        if path == "/api/convergence/descriptions/confirm":
            if not isinstance(body, dict):
                self._json({"error": "invalid_request"}, 400)
                return
            event_id = body.get("event_id")
            description_id = body.get("description_id")
            if not isinstance(event_id, str) or not event_id:
                self._json({"error": "invalid_event"}, 400)
                return
            if not isinstance(description_id, str) or not description_id:
                self._json({"error": "invalid_description"}, 400)
                return
            cache = getattr(self.server, "habituation", None)
            try:
                result = self.server.state.convergence_confirm_description(
                    event_id, description_id, cache=cache)
            except Exception:
                self._json({"error": "confirm unavailable"}, 503)
                return
            if result.get("ok"):
                self._json({"ok": True, "key": result.get("key")})
            else:
                self._json({"ok": False, "reason": result.get("reason")}, 409)
            return
        if path == "/api/convergence/notifications/action":
            if not isinstance(body, dict):
                self._json({"error": "invalid_request"}, 400)
                return
            notification_id = body.get("notification_id")
            action = body.get("action")
            if not isinstance(notification_id, str) or not notification_id:
                self._json({"error": "invalid_notification"}, 400)
                return
            if action not in ("ack", "confirm"):
                self._json({"error": "invalid_action"}, 400)
                return
            try:
                result = self.server.state.convergence_notification_action(
                    notification_id, action)
            except Exception:
                self._json({"error": "notification unavailable"}, 503)
                return
            if result == "ok":
                self._json({"ok": True, "action": action})
            elif result == "unavailable":
                self._json({"error": "convergence unavailable"}, 503)
            else:
                self._json({"error": "notification not found"}, 404)
            return
        if path in ("/api/semantic-events/feedback", "/api/v2/events/feedback"):
            if not isinstance(body, dict):
                self._json({"error": "invalid_feedback"}, 400)
                return
            result = None
            if path == "/api/v2/events/feedback" and \
                    isinstance(body.get("event_id"), str):
                # 默认运行面是收敛链：事件在新库就写新库（并驱动误报学习），
                # 否则落回旧库，旧事件的反馈行为不变。
                try:
                    result = self.server.state.convergence_record_feedback(
                        body.get("event_id"),
                        display_name=body.get("display_name"),
                        misreport=body.get("misreport"),
                        request_id=body.get("request_id"))
                except Exception:  # noqa: BLE001
                    result = None
            if result is None:
                result = self.server.state.record_user_feedback(
                    body.get("event_id"), display_name=body.get("display_name"),
                    misreport=body.get("misreport"), request_id=body.get("request_id"),
                    owner_kind="fact" if path == "/api/v2/events/feedback" else "semantic")
            status = result.get("status")
            if status in ("recorded", "idempotent"):
                self._json({"ok": True, **result})
            else:
                code = (404 if status == "event_not_found" else
                        409 if status == "request_id_conflict" else
                        400 if status in ("invalid_event_id", "invalid_feedback", "invalid_request_id") else 503)
                self._json({"error": status if code != 503 else "feedback_unavailable"}, code)
            return
        if path == "/api/zones/save":
            # 第 45 轮：写库前把请求体校验干净。
            # 此前 body.get("zones", []) 把「字段缺失」解释成「用户清空」：
            # 只传 camera 的请求会写入 [] 并返回 200，重启后空记录仍然生效，
            # 用户已有的区域和规则被静默抹掉。只有**显式** zones=[] 才是清空。
            if not isinstance(body, dict):
                self._json({"error": "invalid_body"}, 400)
                return
            camera_id = body.get("camera")
            if not isinstance(camera_id, str) or not CAMERA_ID_RE.match(camera_id):
                self._json({"error": "invalid_camera"}, 400)
                return
            if "zones" not in body:
                self._json({"error": "missing_zones"}, 400)
                return
            incoming = body.get("zones")
            if not isinstance(incoming, list):
                self._json({"error": "invalid_zones"}, 400)
                return
            try:
                result = self.server.state.save_zones(camera_id, incoming)
            except ValueError as e:
                self._json({"error": str(e)}, 400)
                return
            except WorkbenchDbUnavailable:
                # 第 45 轮：写库失败必须是可识别响应，不能逸出成连接中断。
                # 页面据此保留未保存的编辑并提示重试。
                self._json({"error": "db_unavailable"}, 503)
                return
            self._json({"ok": True, **result})
            return
        if path == "/api/environment/baseline":
            camera_id = body.get("camera", "")
            mode = body.get("mode", "first-use")
            confirmed = body.get("cloud_confirmed", False)
            if not isinstance(confirmed, bool):
                self._json({"error": "cloud_confirmed must be boolean"}, 400)
                return
            if mode not in ("first-use", "review"):
                self._json({"error": "mode must be first-use or review"}, 400)
                return
            state_, payload = self.server.state.establish_environment_baseline(
                camera_id, mode=mode, cloud_confirmed=confirmed)
            if state_ == "unknown":
                self._json({"error": "camera not found", "state": state_}, 404)
                return
            if state_ == "busy":
                self._json({"error": "baseline building in progress",
                            "state": state_}, 409)
                return
            if state_ == "conflict":
                self._json({"error": "baseline pointer changed concurrently",
                            "state": state_}, 409)
                return
            if state_ == "confirmation_required":
                self._json({"error": "cloud confirmation required",
                            "state": state_}, 428)
                return
            if state_ == "frame_unavailable":
                self._json({"error": "camera frame unavailable",
                            "state": state_}, 503)
                return
            if state_ != "ok":
                self._json({"error": "baseline establishment failed",
                            "state": state_}, 503)
                return
            self._json({"ok": True, "state": state_,
                        "baseline": payload})
            return
        if path == "/api/environment/analyze":
            camera_id = body.get("camera", "")
            confirmed = body.get("cloud_confirmed", False)
            if not isinstance(confirmed, bool):
                self._json({"error": "cloud_confirmed must be boolean"}, 400)
                return
            env_status, profile = self.server.state.analyze_environment(
                camera_id, cloud_confirmed=confirmed)
            if env_status == "unknown":
                self._json({"error": "camera not found", "state": env_status}, 404)
                return
            if env_status == "confirmation_required":
                self._json({"error": "cloud confirmation required",
                            "state": env_status}, 428)
                return
            if env_status == "invalid":
                self._json({"error": "model returned invalid profile",
                            "state": env_status}, 422)
                return
            if env_status != "ok":
                self._json({"error": "environment analysis unavailable",
                            "state": env_status}, 503)
                return
            self._json({"ok": True, "state": env_status,
                        "profile": profile})
            return
        if path == "/api/v2/notifications/user-confirm":
            notification_id = body.get("notification_id", "")
            if not isinstance(notification_id, str) or not notification_id                     or "/" in notification_id:
                self._json({"error": "notification_id required"}, 400)
                return
            from .db import confirm_notification_by_user
            conn = self.server.state._conn()
            try:
                result = confirm_notification_by_user(
                    conn, notification_id, at=time.time())
            finally:
                conn.close()
            if result is None:
                self._json({"error": "notification not found"}, 404)
                return
            self._json({"ok": True, "first_user_confirmation": result})
            return
        if path == "/api/v2/notifications/ack":
            notification_id = body.get("notification_id", "")
            if not isinstance(notification_id, str) or not notification_id \
                    or "/" in notification_id:
                self._json({"error": "notification_id required"}, 400)
                return
            try:
                result = self.server.state.acknowledge_notification(
                    notification_id)
            except Exception:
                self._json({"error": "notifications unavailable"}, 503)
                return
            if result is None:
                self._json({"error": "notification not found"}, 404)
                return
            # 幂等：首次回执 True；重复回执 False——都不伪造新的送达或重复提醒。
            self._json({"ok": True, "first_acknowledgement": result})
            return
        if path == "/api/events/feedback":
            eid = body.get("event_id", "")
            feedback = body.get("feedback", "")
            conn = self.server.state._conn()
            # 合并进原 payload（证据不可丢）；事件不存在如实报 404 语义
            row = conn.execute(
                "SELECT payload FROM events WHERE event_id = ?",
                (eid,)).fetchone()
            if row is None:
                conn.close()
                self._json({"error": "event not found"}, 404)
                return
            try:
                payload = json.loads(row["payload"]) if row["payload"] else {}
            except (TypeError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {"original": payload}
            payload["feedback"] = feedback
            conn.execute(
                "UPDATE events SET payload = ? WHERE event_id = ?",
                (json.dumps(payload, ensure_ascii=False), eid))
            conn.commit()
            conn.close()
            self._json({"ok": True})
            return
        if path == "/api/review/reviewed":
            review_id = body.get("review_id") or body.get("seg_id", "")
            from .db import set_reviewed
            conn = self.server.state._conn()
            changed = set_reviewed(conn, review_id)
            conn.close()
            if not changed:
                self._json({"error": "review segment not found"}, 404)
                return
            self._json({"ok": True})
            return
        if path == "/api/patterns/feedback":
            # S3 金标反馈：事件→模式（或直给 pattern_id）→ human-verified/
            # 误报降级；只动模式档案，绝不触碰管理员规则告警真值。
            from .slow_core import SlowCore
            pattern_id = body.get("pattern_id") or ""
            event_id = body.get("event_id") or ""
            misreport = bool(body.get("misreport", False))
            name = body.get("name")
            detail = body.get("detail")
            if (not isinstance(pattern_id, str) or
                    ("/" in pattern_id if pattern_id else False)) or \
                    (not isinstance(event_id, str) or "/" in event_id) or \
                    (not pattern_id and not event_id):
                self._json({"error": "pattern_id or event_id required"},
                           400)
                return
            if name is not None and (not isinstance(name, str)
                                     or not 0 < len(name) <= 16):
                self._json({"error": "name must be 1..16 chars"}, 400)
                return
            conn = self.server.state._conn()
            camera = None
            pid = pattern_id
            if event_id:
                if not isinstance(event_id, str) or "/" in event_id:
                    conn.close()
                    self._json({"error": "invalid event_id"}, 400)
                    return
                core = SlowCore(conn, camera="")   # camera 仅作占位
                pid, camera = core.pattern_of_event(event_id)
                if pid is None:
                    conn.close()
                    self._json({"error": "no slow profile for event"}, 404)
                    return
            if camera is None:
                # 直给 pattern_id：从持久化 row_id（pat-<camera>-<N>）精确
                # 反解相机——两侧各取数字尾段全等，杜绝 pat-3 误配 pat-13。
                want_tail = str(pid).rsplit("-", 1)[-1]
                for row in conn.execute(
                        "SELECT pattern_id, camera FROM patterns").fetchall():
                    rid_text = str(row["pattern_id"])
                    if rid_text.startswith("pat-") and \
                            rid_text.rsplit("-", 1)[-1] == want_tail:
                        camera = row["camera"]
                        break
            if camera is None:
                conn.close()
                self._json({"error": "pattern not found"}, 404)
                return
            try:
                core = SlowCore(conn, camera=camera)
                summary = core.confirm_pattern(
                    pid, name=name, detail=detail, misreport=misreport)
            except ValueError as e:
                conn.close()
                self._json({"error": str(e)}, 400)
                return
            conn.close()
            if summary is None:
                self._json({"error": "pattern not found"}, 404)
                return
            self._json({"ok": True, "pattern": summary})
            return
        self.send_error(404)


class WorkbenchServer(ThreadingHTTPServer):
    """工作台 HTTP 服务（ThreadingHTTPServer，随 NVR 常驻）。

    默认只绑 127.0.0.1：告警流与配置不含鉴权，不暴露局域网；
    远程访问走 SSH 隧道（ssh -L 8600:127.0.0.1:8600 nvr）或加鉴权的反代。
    """

    allow_reuse_address = False

    def server_bind(self):
        super().server_bind()

    def __init__(self, state, host="127.0.0.1", port=8600,
                 habituation=None, bus=None):
        # 收敛设计 §7：工作台无鉴权，底层强制回环；远程必须走 SSH 隧道或
        # 带鉴权的反向代理，不能靠调用方口头约定。
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise OSError("工作台只允许绑定回环地址（收到 %r）" % (host,))
        self.state = state
        # 进程启动标识：后端重启后 SSE 序号会从 1 重来，前端必须能区分
        # "新进程的 1" 与 "旧进程的 1"，否则新事件会被去重表吞掉。
        self.boot_id = uuid.uuid4().hex
        # SSE 通知总线：默认空实例；运行时装配时注入共享实例。
        if bus is None:
            try:
                from .convergence_bus import ConvergenceBus
                bus = ConvergenceBus()
            except Exception:  # noqa: BLE001
                bus = None
        self.bus = bus
        # 习惯化缓存：默认建一个空实例；生产装配可注入共享实例。
        if habituation is None:
            try:
                from .p4_habituation import HabituationCache
                habituation = HabituationCache()
            except Exception:  # noqa: BLE001
                habituation = None
        self.habituation = habituation
        super().__init__((host, port), WorkbenchHandler)
        self.daemon_threads = True
