"""config.py —— 场所档案（venue profile）加载与 fail-closed 校验。

场所档案 = 唯一配置产物，两层：
  venue   场所语义层（多相机共享）：名称等
  cameras 相机工程层（单相机视角）：源/检测绑定/网格/区域/规则/布防表

校验 fail-closed：任何不合法 → 返回错误列表，调用方拒绝布防。
"""

import json
import copy
from pathlib import Path, PureWindowsPath
import re
import sys
from urllib.parse import urlsplit

TIME_RE = __import__("re").compile(r"^([01]\d|2[0-3]):[0-5]\d$")
PRESET_TEMPLATES = ("enter-dwell", "loiter", "immediate")
ENGINES = ("onnx", "none")
SEVERITIES = ("high", "medium", "low")


def effective_retention_days(venue, camera=None):
    """Single policy for events and recordings; legacy event keys are fallback only."""
    camera = camera or {}
    for value in ((venue.get('recording') or {}).get('retention_days'),
                  camera.get('record_retention_days'),
                  (venue.get('events') or {}).get('retention_days'),
                  camera.get('event_retention_days'), 30):
        if value is not None:
            return float(value)


def _validate_material_retention(value):
    """校验磁盘侧有界材料保留配置（第 63 轮）。返回错误列表。

    缺省（None / 未填写）合法——表示**不启用**，由 stats 报 degraded。
    一旦填写就必须是正数：否则上限根本没生效，却会被当成
    "已开启有界保留"——这正是必须拦下的静默降级。
    """
    if value is None:
        return []
    if not isinstance(value, dict):
        return ["material_retention 必须为对象"]
    errs = []
    unknown = set(value) - {"max_bytes", "max_files", "high_watermark"}
    if unknown:
        errs.append("material_retention 不支持的字段：%s"
                    % (", ".join(sorted(unknown)),))
    for key in ("max_bytes", "max_files"):
        if key in value:
            number = value[key]
            if type(number) is not int or number <= 0:
                errs.append("material_retention.%s 必须为正整数" % (key,))
    if "high_watermark" in value:
        number = value["high_watermark"]
        if type(number) not in (int, float) or not 0 < float(number) <= 1:
            errs.append(
                "material_retention.high_watermark 必须为 0..1 的数")
    return errs


def validate_venue(v):
    """校验场所档案，返回错误列表（空列表=合法）。"""
    errs = []
    if not isinstance(v, dict):
        return ["场所档案必须为对象"]
    cams = v.get("cameras")
    if not isinstance(cams, list) or not cams:
        return ["cameras 必须为非空数组"]

    seen_ids = set()
    for cam in cams:
        if not isinstance(cam, dict):
            errs.append("相机条目必须为对象")
            continue
        cid = cam.get("id")
        if not cid or not isinstance(cid, str):
            errs.append("相机缺少非空 id")
            continue
        if cid in seen_ids:
            errs.append(f"相机 id 重复: {cid}")
        seen_ids.add(cid)

        if not isinstance(cam.get("source"), str) or not cam["source"]:
            errs.append(f"{cid}: source 必须为非空字符串")

        if cam.get("vus") is not None:
            # 按相机的 VUS 参数：启动时才报错太晚，加载配置时就拦下。
            from .vus_adapter import VusContractError, validate_pipeline_config
            try:
                validate_pipeline_config(cam["vus"])
            except VusContractError as exc:
                errs.append(f"{cid}: {exc}")

        det = cam.get("detector")
        if not isinstance(det, dict):
            errs.append(f"{cid}: detector 必须为对象")
            continue
        engine = det.get("engine")
        if engine not in ENGINES:
            errs.append(f"{cid}: detector.engine 必须为 onnx|none")
        if engine == "onnx":
            if not isinstance(det.get("model"), str) or not det["model"]:
                errs.append(f"{cid}: onnx 引擎必须给 model 路径")
            classes = det.get("classes")
            if not isinstance(classes, list) or not classes or \
                    not all(isinstance(c, str) for c in classes):
                errs.append(f"{cid}: classes 必须为非空字符串数组")
        # 校验 detector.conf——与运行时 _make_detector 读的字段一致（此前错查 cam.conf）
        conf = det.get("conf")
        if conf is not None and not (isinstance(conf, (int, float)) and 0 < conf <= 1):
            errs.append(f"{cid}: detector.conf 必须在 (0,1]")

        # 源角色（Z2）：source 为兼容真值（缺省同 URL 双角色），可按角色覆盖；
        # 录像默认关闭——配置缺省绝不开启 24/7 录像。
        kind = cam.get("source_kind")
        if kind is not None and kind not in ("rtsp", "file", "camera"):
            errs.append(f"{cid}: source_kind 必须为 rtsp|file|camera")
        # 额外流协议（RTMP/HLS/HTTP-FLV/SRT）沿用 source_kind=rtsp（网络流），
        # 由 URL 决定具体协议与后端，不新增源类型，避免配置面分叉。
        elif kind == "rtsp":
            from .stream_protocols import (ListenNotSupported, detect_protocol,
                                           parse_stream_url)
            source_url = cam.get("source") or cam.get("detect_source") or ""
            if isinstance(source_url, str) and "://" in source_url:
                if detect_protocol(source_url) is None:
                    errs.append(
                        f"{cid}: 无法识别的网络流协议（支持 rtsp/rtmp/"
                        "hls(.m3u8)/http-flv(.flv)/srt）")
                else:
                    # 监听角色必须在**保存/启动前**就拦下，不能等运行期才失败。
                    try:
                        parse_stream_url(source_url)
                    except ListenNotSupported as exc:
                        errs.append(f"{cid}: {exc}；该协议只能拉流")
        for role_key in ("detect_source", "record_source"):
            val = cam.get(role_key)
            if val is not None and (not isinstance(val, str) or not val):
                errs.append(f"{cid}: {role_key} 必须为非空字符串")
        file_mode = cam.get("file_mode")
        if file_mode is not None:
            if file_mode not in ("watch", "analyze"):
                errs.append(f"{cid}: file_mode 必须为 watch|analyze")
            elif file_mode == "analyze" and (
                    kind not in (None, "file")
                    or "://" in str(cam.get("source") or "")):
                errs.append(f"{cid}: file_mode=analyze 只适用于视频文件源")
        start_text = cam.get("file_start_time")
        if start_text is not None:
            if not isinstance(start_text, str) or not _valid_start_time(
                    start_text):
                errs.append(f"{cid}: file_start_time 必须为"
                            " 'YYYY-mm-dd HH:MM:SS' 或纪元秒")
            elif file_mode != "analyze":
                errs.append(f"{cid}: file_start_time 只在 file_mode=analyze"
                            " 时使用")
        record_enabled = cam.get("record_enabled")
        if record_enabled is not None and not isinstance(record_enabled, bool):
            errs.append(f"{cid}: record_enabled 必须为布尔（缺省 False，不默认录像）")
        for key, default_min, allow_zero in (
                ("record_retention_days", 0, True),
                ("record_cap_gb", 0, False),
                ("record_segment_seconds", 10, False)):
            value = cam.get(key)
            if value is None:
                continue
            valid_number = isinstance(value, (int, float)) and \
                not isinstance(value, bool)
            valid_range = value >= default_min if allow_zero \
                else value > default_min
            if not (valid_number and valid_range):
                relation = "≥0" if allow_zero else f">{default_min}"
                errs.append(f"{cid}: {key} 必须为 {relation} 的数值")
        # V-JEPA 段嵌入模型（可选）：字符串路径；缺席=纯结构匹配（零成本降级）
        embed_model = cam.get("slow_embed_model")
        if embed_model is not None and (not isinstance(embed_model, str)
                                        or not embed_model):
            errs.append(f"{cid}: slow_embed_model 必须为非空字符串（可选）")

        grid = cam.get("grid")
        if grid is not None and not isinstance(grid, dict):
            errs.append(f"{cid}: grid 必须为对象")
            grid = {}
        rows = grid.get("rows", 18) if isinstance(grid, dict) else 18
        cols = grid.get("cols", 22) if isinstance(grid, dict) else 22
        if not (isinstance(rows, int) and rows >= 4 and isinstance(cols, int) and cols >= 4):
            errs.append(f"{cid}: grid 行列必须为 ≥4 的整数")

        ncells = rows * cols
        zone_ids = set()
        zones = cam.get("zones")
        if zones is not None and not isinstance(zones, list):
            errs.append(f"{cid}: zones 必须为数组")
            zones = []
        for z in zones or []:
            if not isinstance(z, dict):
                errs.append(f"{cid}: 区域必须为对象")
                continue
            zid = z.get("id")
            if not zid or zid in zone_ids:
                errs.append(f"{cid}: 区域 id 缺失或重复: {zid}")
                continue
            zone_ids.add(zid)
            cells = z.get("cells")
            if not isinstance(cells, list) or not cells or \
                    not all(isinstance(c, int) and 0 <= c < ncells for c in cells):
                errs.append(f"{cid}: 区域 {zid} 的格子索引非法")
            rules = z.get("rules")
            if rules is not None and not isinstance(rules, list):
                errs.append(f"{cid}: 区域 {zid} 的 rules 必须为数组")
                rules = []
            for r in rules or []:
                if not isinstance(r, dict):
                    errs.append(f"{cid}: 规则必须为对象")
                    continue
                if not isinstance(r.get("cls"), str):
                    errs.append(f"{cid}: 规则缺少 cls")
                ds = r.get("dwell_s", 0)
                if not (isinstance(ds, (int, float)) and ds >= 0):
                    errs.append(f"{cid}: dwell_s 必须为 ≥0 数值")
                if r.get("severity") not in (None,) + SEVERITIES:
                    errs.append(f"{cid}: severity 非法")

        schedule = cam.get("schedule")
        if schedule is not None and not isinstance(schedule, list):
            errs.append(f"{cid}: schedule 必须为数组")
            schedule = []
        for w in schedule or []:
            if not isinstance(w, dict) or not (
                    TIME_RE.match(w.get("from", ""))
                    and TIME_RE.match(w.get("to", ""))):
                errs.append(f"{cid}: schedule 必须为 HH:MM 格式")
                break

    errs.extend(_validate_models(v))
    errs.extend(_validate_notify(v))
    errs.extend(_validate_events(v))
    # 第 63 轮：材料保留（磁盘侧有界）此前只被运行时读取，
    # 非法值会被静默忽略、界面上看不出上限从未生效。纳入校验。
    errs.extend(_validate_material_retention(v.get("material_retention")))
    if "l3" in v:
        errs.extend(validate_l3_config(v["l3"]))
    # 阶段 4 的收益裁决门在收敛入口单独执行（scam.enhancement_gate），
    # 不在通用场所档案校验中一刀切，避免误伤旧运行时与既有配置。
    if "asset_paths" in v:
        errs.extend(_validate_asset_paths(v["asset_paths"]))
    return errs


def validate_access_config(value):
    """分级授权配置校验：只校验形状，不读取任何密钥内容。"""
    if not isinstance(value, dict):
        return ["access 必须为对象"]
    errors = []
    if "enabled" in value and type(value["enabled"]) is not bool:
        errors.append("access.enabled 必须为布尔")
    roles = ("viewer", "analyst", "admin")
    tokens = value.get("tokens")
    if tokens is not None:
        if not isinstance(tokens, dict):
            errors.append("access.tokens 必须为对象（令牌 → 角色）")
        else:
            for token, role in tokens.items():
                if not isinstance(token, str) or len(token) < 8:
                    errors.append("access.tokens 的令牌至少 8 个字符")
                    break
                if role not in roles:
                    errors.append("access.tokens 的角色只能为 viewer/analyst/admin")
                    break
    env_map = value.get("token_env")
    if env_map is not None:
        if not isinstance(env_map, dict):
            errors.append("access.token_env 必须为对象（角色 → 环境变量名）")
        else:
            for role, name in env_map.items():
                if role not in roles:
                    errors.append("access.token_env 的角色只能为 viewer/analyst/admin")
                    break
                if not isinstance(name, str) or not name:
                    errors.append("access.token_env 的值必须为环境变量名")
                    break
    return errors


def validate_l3_config(value):
    """离线配置合同；只校验字面值，不查询DNS或验证远端模型能力。"""
    if not isinstance(value, dict):
        return ["l3 必须为对象"]
    errors = []
    if "enabled" in value and type(value["enabled"]) is not bool:
        errors.append("l3.enabled 必须为布尔")
    if "narrative" in value and type(value["narrative"]) is not bool:
        errors.append("l3.narrative 必须为布尔")
    if "structured" in value and type(value["structured"]) is not bool:
        errors.append("l3.structured 必须为布尔")
    # 云端协议：显式选择，不认识就报错（静默回退会让用户以为在用 A 实际用了 B）
    if "protocol" in value:
        protocol = value.get("protocol")
        if protocol not in (None, "", "openai", "anthropic", "gemini"):
            errors.append("l3.protocol 只能为 openai/anthropic/gemini")
    # 重试：次数必须是非负整数（1 = 不重试），上限与等待封顶同理
    attempts = value.get("max_attempts")
    if attempts is not None:
        if type(attempts) is not int or not 1 <= attempts <= 10:
            errors.append("l3.max_attempts 必须是 1-10 的整数")
    cap = value.get("retry_after_cap")
    if cap is not None:
        if type(cap) not in (int, float) or not 0 <= float(cap) <= 300:
            errors.append("l3.retry_after_cap 必须是 0-300 的秒数")
    # 通用视觉语言模型通道：本地理解用哪套装载器
    if "channel" in value:
        channel = value.get("channel")
        if channel not in (None, "", "transformers", "hf-vlm", "ollama"):
            errors.append("l3.channel 只能为 transformers/hf-vlm/ollama")
    # 精度：与 provider 侧同一组档位，选错当场拒绝而不是运行时才炸
    if "dtype" in value:
        dtype = value.get("dtype")
        if dtype not in (None, "", "float32", "bfloat16", "float16"):
            errors.append("l3.dtype 只能为 float32/bfloat16/float16")
        # 跨字段：FP16 只有通用适配（hf-vlm）真支持。专用适配的装载器
        # 明确只接受 float32/bfloat16，选了会在重启后装配失败——此前那里
        # 被吞成一句"本地理解后端不可用"，界面看着配好了、实际跑不起来。
        # 在保存阶段就拒绝，不让用户走到"保存成功、重启后功能消失"。
        channel = value.get("channel") or "transformers"
        if dtype == "float16" and str(channel).strip().lower() != "hf-vlm":
            errors.append(
                "l3.dtype=float16 需要 l3.channel=hf-vlm；"
                "专用适配（transformers）只支持 float32/bfloat16")
    policy = value.get("policy")
    if policy is not None:
        if not isinstance(policy, dict):
            errors.append("l3.policy 必须为对象")
        else:
            role = policy.get("role")
            # generic 是第 11 轮引入的中性角色：不预设业务场景。
            if role is not None and role not in (
                    "generic", "nanny", "guard", "custom"):
                errors.append(
                    "l3.policy.role 只能为 generic/nanny/guard/custom")
            requirements = policy.get("requirements")
            if requirements is not None:
                if not isinstance(requirements, list):
                    errors.append("l3.policy.requirements 必须为字符串列表")
                else:
                    for item in requirements:
                        if not isinstance(item, str) or not item.strip():
                            errors.append(
                                "l3.policy.requirements 每条都必须是非空字符串")
                            break
                        if len(item) > 300:
                            errors.append(
                                "l3.policy.requirements 单条不得超过 300 字")
                            break
            memories = policy.get("memories")
            if memories is not None and not isinstance(memories, list):
                errors.append("l3.policy.memories 必须为列表")
            unknown = set(policy) - {"role", "requirements", "memories",
                                     "venue_note"}
            if unknown:
                errors.append("l3.policy 不支持的字段：%s"
                              % (", ".join(sorted(unknown)),))
    # 延迟预算：帧数与描述字数直接影响单次推理耗时（实测每帧约 2.8s、
    # 每字约 0.05s）。两个键与本地/云端无关，统一在这里校验，
    # 坏值给出明确提示，而不是装配时抛异常。
    # 第 61 轮（C1）：长事件增量提交参数。生产必须真正读取这些值，
    # 因此在这里校验（坏值给明确提示，不写死数字）。
    incremental = value.get("incremental")
    if incremental is not None:
        if not isinstance(incremental, dict):
            errors.append("l3.incremental 必须为对象")
        else:
            unknown = set(incremental) - {"enabled", "min_interval_s",
                                          "max_wait_s", "turn_motion"}
            if unknown:
                errors.append("l3.incremental 不支持的字段：%s"
                              % (", ".join(sorted(unknown)),))
            for key, low, high in (("min_interval_s", 0, 3600),
                                    ("max_wait_s", 0, 86400),
                                    ("turn_motion", 0, 1)):
                if key in incremental:
                    number = incremental[key]
                    if type(number) not in (int, float) or \
                            not low <= float(number) <= high:
                        errors.append(
                            "l3.incremental.%s 必须为 %d..%d 的数值"
                            % (key, low, high))
            if "enabled" in incremental and \
                    not isinstance(incremental["enabled"], bool):
                errors.append("l3.incremental.enabled 必须为布尔值")
    for key, low, high in (("onset_frames", 1, 3),
                           ("max_new_tokens", 32, 2048)):
        if key in value:
            number = value[key]
            if type(number) is not int or not low <= number <= high:
                errors.append(
                    "l3.%s 必须为 %d..%d 的整数" % (key, low, high))
    provider = value.get("provider", "local")
    if provider not in ("local", "cloud"):
        errors.append("l3.provider 必须为 local|cloud")
        return errors
    # 禁止在任意L3配置内保存密钥字面值，连禁用配置也不能携带。
    pending = [value]
    secret_literal = False
    while pending:
        entry = pending.pop()
        if isinstance(entry, dict):
            secret_literal |= any(str(key).casefold() in
                                  ("api_key", "token", "password") for key in entry)
            pending.extend(entry.values())
        elif isinstance(entry, list):
            pending.extend(entry)
    if secret_literal:
        errors.append("l3 不接受密钥字面值，请仅填写 key_env 环境变量名")
    if provider == "local":
        if value.get("enabled") is True:
            path = value.get("model_path")
            if not isinstance(path, str) or not path.strip() or len(path) > 4096:
                errors.append("启用本地 L3 时必须填写 model_path")
        return errors
    if value.get("image_upload_consent") is not True:
        errors.append("使用云端理解前必须明确同意外发图片")
    if value.get("vision_capable") is not True:
        errors.append("必须明确声明所选云模型支持图片；此声明不是能力验证")
    base = value.get("base_url")
    try:
        valid = isinstance(base, str) and 0 < len(base) <= 2048
        valid = valid and not any(c.isspace() or ord(c) < 32 for c in base)
        parsed = urlsplit(base) if valid else None
        valid = valid and parsed.scheme == "https" and bool(parsed.hostname)
        valid = valid and not parsed.username and not parsed.password and "@" not in parsed.netloc
        valid = valid and "?" not in base and "#" not in base and "\\" not in base
        if valid:
            port = parsed.port  # 坏端口/IPv6结构在保存前拒绝；不访问网络。
            valid = port is None or 1 <= port <= 65535
    except ValueError:
        valid = False
    if not valid:
        errors.append("l3.base_url 必须为无凭据、查询或片段的 HTTPS API 前缀")
    model = value.get("model")
    if (not isinstance(model, str) or not model.strip() or len(model) > 256
            or any(ord(c) < 32 for c in model)):
        errors.append("l3.model 必须为非空云模型名称")
    # 密钥来源二选一：
    #   key_env     —— 环境变量名（既有部署与高级用户）
    #   api_key_ref —— 本机密钥存储里的引用名（界面填写后保存的位置）
    # 两者都只是**名字**，密钥值本身绝不进配置。
    env = value.get("key_env")
    ref = value.get("api_key_ref")
    if env is not None and (not isinstance(env, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]{0,127}", env)):
        errors.append("l3.key_env 必须为合法环境变量名，不是密钥内容")
    if ref is not None:
        from .secrets import validate_ref
        if not validate_ref(ref):
            errors.append("l3.api_key_ref 必须为合法引用名（字母数字与 ._-）")
    if env is None and ref is None:
        errors.append("l3 需要 key_env 或 api_key_ref 指明密钥来源")
    # 调用配额：可选；写了就必须是正整数，避免写错静默失效。
    for key in ("cloud_max_calls_per_hour", "cloud_max_calls_per_day"):
        raw = value.get(key)
        if raw is None:
            continue
        if type(raw) is not int or raw <= 0:
            errors.append("l3.%s 必须为正整数" % (key,))
    # 回退参数：可选；写了就必须合法，否则回退会在运行时静默不生效。
    threshold = value.get("fallback_after_failures")
    if threshold is not None and (type(threshold) is not int or threshold <= 0):
        errors.append("l3.fallback_after_failures 必须为正整数")
    cooldown = value.get("fallback_cooldown_s")
    if cooldown is not None and (
            type(cooldown) not in (int, float) or cooldown < 0):
        errors.append("l3.fallback_cooldown_s 必须为非负数")
    return errors


def _valid_start_time(text):
    """文件开头真实时间：本地 'YYYY-mm-dd HH:MM:SS'（或 T 分隔）或纪元秒。"""
    import time as _time
    try:
        float(text)
        return True
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            _time.strptime(text, fmt)
            return True
        except ValueError:
            continue
    return False


def _number_ge_zero(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and value >= 0


def _validate_events(v):
    """事件保留：场所 events.retention_days 与相机 event_retention_days。"""
    errs = []
    events = v.get("events")
    if events is not None:
        if not isinstance(events, dict):
            errs.append("events 必须为对象")
        elif "retention_days" in events and \
                not _number_ge_zero(events["retention_days"]):
            errs.append("events.retention_days 必须为 ≥0 的数值（0=不清理）")
    for cam in v.get("cameras") or ():
        if not isinstance(cam, dict) or "event_retention_days" not in cam:
            continue
        if not _number_ge_zero(cam["event_retention_days"]):
            errs.append("%s: event_retention_days 必须为 ≥0 的数值（0=不清理）"
                        % (cam.get("id"),))
    return errs


def _validate_models(v):
    """模型通道配置（可选顶层 models 段）——本地通道可指定本地模型名。"""
    models = v.get("models")
    if models is None:
        return []
    if not isinstance(models, dict):
        return ["models 必须为对象"]
    errs = []
    channel = models.get("channel", "local")
    if channel not in ("local", "cloud"):
        errs.append("models.channel 必须为 local|cloud")
    for key in ("model", "base"):
        value = models.get(key)
        if value is not None and (not isinstance(value, str) or not value):
            errs.append(f"models.{key} 必须为非空字符串")
    if channel == "cloud" and not models.get("model"):
        errs.append("models.channel=cloud 时必须指定 models.model")
    return errs


def _validate_notify(v):
    """通知出口配置（可选顶层 notify 段）——fail-closed 校验。"""
    errs = []
    notify = v.get("notify")
    if notify is None:
        return errs
    if not isinstance(notify, dict):
        return ["notify 必须为对象"]
    mqtt = notify.get("mqtt")
    if mqtt is not None:
        if not isinstance(mqtt, dict) or not mqtt.get("host") or \
                not isinstance(mqtt.get("host"), str):
            errs.append("notify.mqtt 必须为对象且 host 为非空字符串")
        else:
            port = mqtt.get("port", 1883)
            if not (isinstance(port, int) and not isinstance(port, bool)
                    and 1 <= port <= 65535):
                errs.append("notify.mqtt.port 必须为 1..65535 整数")
            for key in ("topic_prefix", "user", "pass"):
                val = mqtt.get(key)
                if val is not None and not isinstance(val, str):
                    errs.append(f"notify.mqtt.{key} 必须为字符串")
    webhook = notify.get("webhook")
    if webhook is not None:
        if not isinstance(webhook, dict) or \
                not isinstance(webhook.get("url"), str) or \
                not webhook["url"].lower().startswith(
                    ("http://", "https://")):
            errs.append("notify.webhook 必须为对象且 url 为 http(s) 字符串")
    push = notify.get("push")
    if push is not None and push not in ("auto", "all", "objects", "rules"):
        errs.append("notify.push 只能为 auto / all / objects / rules")
    return errs


def read_venue_json(path):
    """按 UTF-8 读取场所档案，容忍 BOM。

    第 47 轮：运行时一直用 utf-8-sig，而配置修改入口和向导内第二次读取
    用的是 utf-8。同一份带 BOM 的合法档案于是「能启动、不能在向导里编辑」，
    编辑路径把它当成不可读并返回 E-W11-004。现在所有读取都走这里。

    解析失败仍抛 ValueError（调用方拒绝覆盖），语义不变。
    """
    import io
    with io.open(path, encoding="utf-8-sig") as handle:
        return json.load(handle)


def load_venue(path):
    """读取场所档案 JSON；解析失败抛 ValueError（调用方拒绝布防）。"""
    value = read_venue_json(path)
    return resolve_venue_asset_paths(value, path)


def _validate_asset_paths(value):
    if (not isinstance(value, dict)
            or value.get("schema") != "scam.package-assets/v1"
            or value.get("root") not in ("config", "install")
            or set(value) - {"schema", "root"}):
        return ["asset_paths 必须声明 scam.package-assets/v1 与 config|install 根"]
    return []


def _frozen_install_root():
    """仅识别正式 backend 子目录布局；不依赖cwd或向任意父目录搜索。"""
    if not getattr(sys, "frozen", False):
        raise ValueError("源码运行的 install 资产模式需要显式 install_root")
    executable = Path(sys.executable).resolve()
    if (not executable.is_file()
            or executable.name.casefold() != "semantic-camera-backend.exe"
            or executable.parent.name.casefold() != "backend"
            or not (executable.parent.parent / "SemanticCamera.Desktop.dll").is_file()):
        raise ValueError("install 资产根不符合桌面壳/backend 安装布局")
    return executable.parent.parent


def resolve_venue_asset_paths(value, path, install_root=None):
    """仅显式打包配置解析模型资产；无marker和用户绝对路径原样保留。

    config根为配置父目录；install根为显式绝对根或严格冻结桌面布局。
    不修改输入、不chdir、不检查/载入模型，不触碰相机source和凭据。
    """
    if not isinstance(value, dict) or "asset_paths" not in value:
        return value
    marker = value["asset_paths"]
    errors = _validate_asset_paths(marker)
    if errors:
        raise ValueError(errors[0])
    if marker["root"] == "config":
        root = Path(path).resolve().parent
    elif install_root is not None:
        root = Path(install_root)
        if not root.is_absolute():
            raise ValueError("install_root 必须为显式绝对路径")
        root = root.resolve()
    else:
        root = _frozen_install_root()
    result = copy.deepcopy(value)

    def rewrite(container, key):
        if not isinstance(container, dict) or key not in container:
            return
        text = container[key]
        if text is None or text == "":
            return
        if not isinstance(text, str) or any(ord(c) < 32 for c in text):
            raise ValueError("打包模型资产路径必须为无控制字符的字符串")
        windows = PureWindowsPath(text)
        if windows.is_absolute() or Path(text).is_absolute():
            return  # 显式用户绝对路径不改写、不访问。
        if windows.drive or windows.root or ":" in text:
            raise ValueError("打包模型资产路径不能为含糊的驱动器相对路径")
        target = (root / text).resolve()
        if not target.is_relative_to(root):
            raise ValueError("打包模型资产相对路径越出已声明根")
        container[key] = str(target)

    cameras = result.get("cameras")
    for camera in cameras if isinstance(cameras, list) else ():
        if isinstance(camera, dict):
            rewrite(camera.get("detector"), "model")
    for key in ("repo_path", "checkpoint"):
        rewrite(result.get("l2"), key)
    local = result.get("l3")
    if isinstance(local, dict) and local.get("provider", "local") == "local":
        rewrite(local, "model_path")
    return result
