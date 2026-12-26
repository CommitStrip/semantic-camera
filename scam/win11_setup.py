"""Win11 首次摄像头接入向导。

只在配置不存在（或明确要求恢复）时绑定 127.0.0.1 临时端口。页面复用
``scam/ui`` 的唯一一套前端，以 setup 模式直接进入首次引导；浏览器提交一次后
原子创建配置并退出。向导不自动发现、不自动上传、不自动布防。未提供检测模型
时，用户必须明确选择“仅预览不告警”，避免把无检测能力伪装成可值守状态。
"""

import hashlib
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from .config import validate_venue, validate_l3_config
from .platform import open_browser


_CAMERA_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class SetupRejected(ValueError):
    """向导校验失败：文案由本模块固定产出，可以安全回显给浏览器。"""
_MAX_BODY = 16 * 1024


def _clean_source(kind, source):
    if kind not in ("rtsp", "file", "camera"):
        raise ValueError("来源类型必须为 RTSP、本地文件或本机摄像头")
    if not isinstance(source, str) or not source.strip() or len(source) > 2048:
        raise ValueError("来源地址不能为空且不能超过 2048 个字符")
    source = source.strip()
    if any(ord(char) < 32 for char in source):
        raise ValueError("来源地址含有非法控制字符")
    if kind == "rtsp":
        parsed = urlsplit(source)
        if parsed.scheme not in ("rtsp", "rtsps") or not parsed.hostname:
            raise ValueError("RTSP 地址必须以 rtsp:// 或 rtsps:// 开头并包含主机")
    elif kind == "camera" and not source.isdigit():
        raise ValueError("本机摄像头编号必须是 0、1、2 等非负整数")
    return source


def _clean_display_name(value):
    """显示名：只做展示；内部 id 由后端生成，不让用户碰。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("显示名必须是文本")
    text = value.strip()
    if not text or len(text) > 64:
        raise ValueError("显示名不能为空且不能超过 64 个字符")
    if any(ord(char) < 32 for char in text):
        raise ValueError("显示名含有非法控制字符")
    return text


def _generated_camera_id(name):
    """按显示名生成内部 id；中文名没有 ASCII 片段时退回 camera。"""
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", str(name or "")).strip("-").lower()
    return slug[:32] or "camera"


def build_initial_venue(payload):
    """把不可信浏览器输入转换为最小场所档案；失败即拒绝。

    界面只要求显示名：内部 id 缺省时按显示名生成，用户不再看到
    “相机 ID（字母、数字、下划线）”这类内部概念。旧调用方仍可显式传 id。
    """
    if not isinstance(payload, dict):
        raise ValueError("请求必须是对象")
    name = _clean_display_name(payload.get("name"))
    camera_id = payload.get("camera_id")
    if camera_id is None or camera_id == "":
        if not name:
            raise ValueError("请填写摄像头的显示名")
        camera_id = _generated_camera_id(name)
    if not isinstance(camera_id, str) or not _CAMERA_ID_RE.fullmatch(camera_id):
        raise ValueError("相机 ID 只能包含字母、数字、下划线和连字符")
    kind = payload.get("source_kind")
    source = _clean_source(kind, payload.get("source"))
    model = payload.get("detector_model", "")
    if not isinstance(model, str) or len(model) > 1024:
        raise ValueError("检测模型路径非法")
    model = model.strip()
    monitor_only = payload.get("monitor_only") is True
    if not model and not monitor_only:
        raise ValueError("未提供检测模型时，必须明确选择“仅预览不告警”")
    record_enabled = payload.get("record_enabled") is True
    retention = payload.get("record_retention_days", 30)
    if record_enabled and (type(retention) is not int
                           or not 0 <= retention <= 3650):
        raise ValueError("录像保留天数必须是 0 到 3650 的整数")

    # 第 46 轮：类别不再写死 ["person"]。
    #   - 表单未选类别（detector_classes 缺省）→ 沿用出厂人物默认，
    #     保持新建相机行为不变（旧配置也不受影响）；
    #   - 表单显式选了类别 → 按该权重支持集校验后采用，不合法即拒绝；
    #   - 权重不认识 → normalize_classes 抛 ValueError，向导当场报错，
    #     不会存进一个运行时必然加载失败的配置。
    raw_classes = payload.get("detector_classes")
    if model:
        from .detector_config import normalize_classes
        try:
            classes = normalize_classes(
                model, raw_classes if raw_classes else ["person"])
        except ValueError as exc:
            raise ValueError("检测类别与权重不匹配：%s" % (exc,))
        detector = {"engine": "onnx", "model": model,
                    "classes": classes, "conf": 0.4}
    else:
        detector = {"engine": "none"}
    camera = {
        "id": camera_id,
        "enabled": True,
        "source": source,
        "source_kind": kind,
        "detector": detector,
        "record_enabled": record_enabled,
        "grid": {"rows": 18, "cols": 22},
        "zones": [],
        "schedule": [{"from": "00:00", "to": "23:59"}],
    }
    if name:
        camera["name"] = name
    venue = {
        "version": "0.3",
        # 新版本创建的配置：标记策略默认是中性。旧配置没有这个键，
        # 运行时会沿用它们原本的 guard 行为（不静默改变既有告警语义）。
        "policy_defaults": "generic",
        "venue": "win11-workstation",
        # New setup expresses the user's unchecked option explicitly; missing
        # l3 remains a legacy-configuration signal in the runtime.
        # 长事件增量提交同样是"没勾就不开"：写出来让出厂配置自解释，
        # 而不是靠运行时 cfg.get('enabled', False) 的缺省值兜着。
        # 增量理解默认开启：事件会被聚合成一条，但**过程要逐段描述**，
        # 否则一条十分钟的事件只剩开头结尾两句话，中间发生的事全丢。
        # 8 秒一段是 VUS 实测的性价比点：再密就是白花钱，再疏就漏掉转折。
        "l3": {"enabled": False,
               "incremental": {"enabled": True, "min_interval_s": 8,
                               "max_wait_s": 20, "turn_motion": 0.02}},
        # 出厂增强链显式关闭：不依赖"缺键即关闭"的隐式行为（新配置缺键
        # 在运行时反而会默认装配），需要四层时在配置里写 enabled=true。
        "enhancement": {"enabled": False},
        "recording": {"enabled": record_enabled},
        "cameras": [camera],
    }
    if record_enabled:
        venue["recording"].update({
            "retention_days": int(retention),
            "storage_root": os.path.join("storage", "recordings"),
        })
    if "l3" in payload:
        l3 = dict(payload["l3"]) if isinstance(payload["l3"], dict) else {}
        # 界面填的密钥**不进场所档案**：先落到本机密钥存储，
        # 档案里只保留一个引用名（api_key_ref）。
        # 这样既能让用户直接在界面上填密钥，又不破坏
        # "配置里绝不出现密钥字面值" 的既有约束。
        raw_key = l3.pop("api_key", None)
        if isinstance(raw_key, str) and raw_key.strip():
            from .secrets import set_secret
            if l3.get("provider", "local") == "cloud":
                ref = "cloud-%s" % (camera_id,)
                if not set_secret(ref, raw_key):
                    raise SetupRejected("密钥保存失败，请检查本机数据目录权限")
                l3["api_key_ref"] = ref
        # 界面里的数字是文本：这里统一转成整数或丢弃空值，
        # 否则校验会因为类型不符直接拒绝（用户会以为是自己填错了）。
        for key in ("cloud_max_calls_per_hour", "cloud_max_calls_per_day",
                    "fallback_after_failures", "onset_frames"):
            if key not in l3:
                continue
            raw = l3[key]
            if isinstance(raw, str):
                text = raw.strip()
                if not text:
                    l3.pop(key, None)
                    continue
                if not text.isdigit():
                    raise SetupRejected("%s 必须为正整数" % (key,))
                l3[key] = int(text)
            elif type(raw) is not int:
                raise SetupRejected("%s 必须为正整数" % (key,))
        errors = validate_l3_config(l3)
        if errors:
            raise SetupRejected("；".join(errors))
        # 档案只保存已公开字段；密钥值本身永远不写进档案。
        # 云端路径同样允许保存本地回退模型与配额：
        # 回退后端需要 model_path 才能构建，界面不给这个字段的话，
        # 用户配了云端就永远得不到回退（实测确认过这个断点）。
        keys = (("enabled", "provider", "base_url", "model", "key_env",
                 "api_key_ref", "image_upload_consent", "vision_capable",
                 "model_path", "fallback_after_failures",
                 "fallback_cooldown_s", "cloud_max_calls_per_hour",
                 "cloud_max_calls_per_day", "onset_frames", "policy",
                 "channel")
                if l3.get("provider", "local") == "cloud" else
                ("enabled", "provider", "channel", "base_url", "model",
                 "model_path", "onset_frames", "policy"))
        venue["l3"] = {key: l3[key] for key in keys if key in l3}
        # 审计 06（P0）：L4 是理解主链的一部分，向导必须把它落进配置，
        # 否则本地路径拿不到 L4 与 EventProgress。默认随理解开关启用；
        # 向导若显式传 `l4.enabled=false` 则尊重（不强行打开）。
        l4 = payload["l3"].get("l4") if isinstance(payload["l3"], dict) else None
        l4_enabled = (l4 or {}).get("enabled") if isinstance(l4, dict) else None
        if l4_enabled is None:
            l4_enabled = bool(venue["l3"].get("enabled") is True)
        venue["l3"]["l4"] = {"enabled": bool(l4_enabled)}
        # 增量理解默认关闭：向导不提供该开关时也把默认值写进档案，
        # 让"出厂即关闭"在配置里可见，而不是只能读代码才知道。
        venue["l3"].setdefault(
            "incremental",
            {"enabled": True, "min_interval_s": 8,
             "max_wait_s": 20, "turn_motion": 0.02})
    if "notify_push" in payload and payload["notify_push"] is not None:
        push = str(payload["notify_push"]).strip()
        if push not in ("auto", "all", "objects", "rules"):
            raise ValueError("notify_push 只能为 auto/all/objects/rules")
        venue["notify"] = {"push": push}
    errors = validate_venue(venue)
    if errors:
        raise SetupRejected("；".join(errors))
    return venue


def merge_venue_for_edit(existing, payload):
    """编辑模式：**以原档案为基底**，只写入向导实际编辑的字段。

    第 37 轮重写。上一版先 build_initial_venue() 再逐字段写回，
    结果首次配置的默认值（enabled/grid/zones/schedule/detector 默认档）
    会覆盖目标相机上的真实设置——实测只改显示名时 enabled、grid、conf、
    schedule、zones 五处全被改掉。

    正确语义：
      - 原档案就是基底，不做任何"生成默认值再合并"；
      - 只写向导表单**实际提交**的字段（白名单），其余原样保留；
      - enabled 不在表单里 → 永不触碰（停用的相机保持停用）；
      - grid/zones/schedule/detector 的 classes、conf 等不在表单里 → 保留；
      - 场所级 l3/recording 按表单是否提供对应段落更新；
      - 目标 id 不在原档案 → 追加新相机（不删除既有相机）。
    """
    if not isinstance(existing, dict):
        # 原档案缺失/损坏：明确报错。绝不能退回首次创建逻辑再覆盖——
        # 那等于拿一份默认配置悄悄替换用户的现场配置。
        raise SetupRejected(
            "编辑保存失败：原配置档案不可读 E-W11-004；已保留原文件，未做修改")
    cameras = existing.get("cameras")
    if not isinstance(cameras, list):
        cameras = []
    payload = payload if isinstance(payload, dict) else {}
    merged = dict(existing)                       # 场所级未知字段原样带过
    target_id = payload.get("camera_id")
    # ---- 输入规范化（与向导相同的清洗规则，但不生成默认结构）----
    name = _clean_display_name(payload.get("name"))
    kind = payload.get("source_kind")
    source = _clean_source(kind, payload.get("source"))
    model = payload.get("detector_model", "")
    if not isinstance(model, str) or len(model) > 1024:
        raise SetupRejected("检测模型路径非法")
    model = model.strip()
    monitor_only = payload.get("monitor_only") is True
    if not model and not monitor_only:
        raise SetupRejected(
            "未提供检测模型时，必须明确选择仅预览不告警")
    record_enabled = payload.get("record_enabled") is True
    retention = payload.get("record_retention_days", 30)
    if record_enabled and (type(retention) is not int
                           or not 0 <= retention <= 3650):
        raise SetupRejected("录像保留天数必须是 0 到 3650 的整数")
    # 第 46 轮：编辑模式此前只提交 engine/model，classes/conf 一律保留原值,
    # 于是用户能在界面上换权重却无法改类别，换到通用权重后仍然只跑
    # person —— 静默错配。现在：
    #   - 表单**没提交** detector_classes → 保持原 classes（旧行为不变）；
    #   - 表单**提交了** → 按新权重支持集校验后采用；
    #   - 换了权重但没提交类别 → 用新权重的支持集校验原类别，
    #     不兼容就拒绝（不能保留无效类别，也不替用户自动扩大到全部）。
    raw_classes = payload.get("detector_classes")
    # 目标相机的原档案（循环里才写回，这里先取出来做类别兼容判断）。
    _prior_camera = next(
        (c for c in cameras
         if isinstance(c, dict) and c.get("id") == target_id), None)
    if model:
        previous = (_prior_camera.get("detector") or {}
                    if isinstance(_prior_camera, dict) else {})
        prior_classes = previous.get("classes")
        weight_changed = (str(previous.get("model") or "") != model)
        if raw_classes:
            # 表单显式提交类别 → 按(可能是新的)权重校验后采用。
            try:
                from .detector_config import normalize_classes
                detector = {"engine": "onnx", "model": model,
                            "classes": normalize_classes(
                                model, raw_classes)}
            except ValueError as exc:
                raise SetupRejected(
                    "检测类别与权重不匹配：%s" % (exc,))
        elif prior_classes and weight_changed:
            # 换了权重但没提交类别：用新权重的支持集校验原有类别。
            # 不兼容 → 拒绝（不能保留无效类别，也不替用户自动扩大）。
            try:
                from .detector_config import normalize_classes
                detector = {"engine": "onnx", "model": model,
                            "classes": normalize_classes(
                                model, prior_classes)}
            except ValueError as exc:
                raise SetupRejected("检测类别与权重不匹配：%s" % (exc,))
        else:
            # 没提交类别、也没换权重（或旧档案本就没有 classes）：
            # 只改 model 键，classes/conf 由键级合并保留原值。
            # 这里绝不能新填 person——旧配置无 classes 时那样会凭空
            # 写入一个原档案没有的字段，破坏"未展示字段保持原样"。
            detector = {"engine": "onnx", "model": model}
    else:
        detector = {"engine": "none"}

    # ---- 相机字段白名单：只有表单提交且有效的键才写入 ----
    updates = {}
    if name:
        updates["name"] = name
    if kind and source:
        updates["source_kind"] = kind
        updates["source"] = source
    if model or monitor_only:
        # detector 只改 engine/model 两个键；classes/conf 等子键是原档案的
        # 真实设置（表单不展示），整包覆盖会把 0.7 的阈值悄悄改回 0.4。
        updates["detector"] = "__MERGE_DETECTOR__"
    # 第 38 轮：record_enabled 与原相机一致时不写——表单每次都提交它，
    # 无条件写入会把用户没改过的字段也覆盖掉；只有真实改过才生效。
    updates["__record_changed__"] = "__MAYBE__"

    # 目标相机当前的单路录像值：用于判断用户是否真实修改过。
    _target_camera = next((c for c in cameras
                          if isinstance(c, dict) and c.get("id") == target_id),
                         None)
    _record_origin = (_target_camera.get("record_enabled") is True
                      if isinstance(_target_camera, dict) else None)
    new_list = []
    replaced = False
    for camera in cameras:
        if (not replaced and isinstance(camera, dict)
                and camera.get("id") == target_id):
            updated = dict(camera)      # 基底 = 原相机，含全部未展示字段
            for key, value in updates.items():
                if key == "__record_changed__":
                    # 只有表单提交值与原值不同（真实修改）才写。
                    if "record_enabled" in payload and record_enabled != _record_origin:
                        updated["record_enabled"] = record_enabled
                    continue
                if value == "__MERGE_DETECTOR__":
                    # 键级合并：保留原 detector 的 classes/conf 等子键。
                    merged_det = dict(camera.get("detector") or {})
                    merged_det.update(detector)
                    # engine=none 表示用户改成仅预览：清掉模型类键。
                    if detector.get("engine") == "none":
                        merged_det = {"engine": "none"}
                    updated["detector"] = merged_det
                else:
                    updated[key] = value
            new_list.append(updated)
            replaced = True
        else:
            new_list.append(camera)
    if not replaced and target_id:
        # 新增相机：这里才允许完整默认结构（新相机没有可保留的东西）。
        fresh = build_initial_venue(payload)
        fresh_camera = dict((fresh.get("cameras") or [{}])[0])
        if isinstance(fresh_camera.get("detector"), dict):
            fresh_camera["detector"].setdefault("classes", ["person"])
            fresh_camera["detector"].setdefault("conf", 0.4)
        new_list.append(fresh_camera)
    merged["cameras"] = new_list

    # ---- 场所级 recording：只响应明确的场所级操作（第 38 轮）----
    # 此前拿表单提交的相机级 record_enabled 直接写场所开关：相机 A
    # 单独关录像时，给 A 改个名就把整个场所的录像关掉了。现在场所开关
    # 只在表单显式提交 venue_record_enabled 且与原值不同时才更新。
    venue_rec = existing.get("recording") or {}
    if isinstance(venue_rec, dict):
        merged["recording"] = dict(venue_rec)
        new_venue_enabled = payload.get("venue_record_enabled")
        if isinstance(new_venue_enabled, bool):
            old_venue_enabled = venue_rec.get("enabled") is True
            if new_venue_enabled != old_venue_enabled:
                merged["recording"]["enabled"] = new_venue_enabled
        if "record_retention_days" in payload:
            old_days = venue_rec.get("retention_days")
            if record_enabled and int(retention) != old_days:
                merged["recording"]["retention_days"] = int(retention)
                merged["recording"].setdefault("storage_root",
                                         os.path.join("storage", "recordings"))

    # ---- 场所级 l3：只合并表单**实际提交**的键（第 38 轮）----
    # 不能整包吸收 build_initial_venue 的输出：它会派生 l4 等默认键，
    # 用户只改相机名时也会被写进档案，造成无关差异。
    if "l3" in payload:
        fresh_full = build_initial_venue(payload)
        fresh_l3 = fresh_full.get("l3")
        submitted = payload.get("l3") or {}
        if isinstance(fresh_l3, dict) and isinstance(submitted, dict):
            old_l3 = dict(existing.get("l3") or {})
            for key in submitted:
                if key == "api_key":
                    continue
                if key in fresh_l3:
                    old_l3[key] = fresh_l3[key]
            merged["l3"] = old_l3

    if "notify_push" in payload and payload["notify_push"] is not None:
        push = str(payload["notify_push"]).strip()
        if push not in ("auto", "all", "objects", "rules"):
            raise SetupRejected("notify_push 只能为 auto/all/objects/rules")
        notify_cfg = dict(existing.get("notify") or {})
        notify_cfg["push"] = push
        merged["notify"] = notify_cfg

    errors = validate_venue(merged)
    if errors:
        raise SetupRejected("；".join(errors))
    return merged


def write_config_atomic(path, venue, *, overwrite=False):
    """写入配置：默认独占创建；显式 overwrite 时原子替换。

    为什么需要两条路径：首次配置必须坚持"绝不覆盖已有文件"
    （防止误覆盖别人的现场配置）；但用户改配置时又必须能替换。
    因此覆盖只在显式声明时发生，并且**保留上一版为 .bak**，
    写坏可回退。

    原子性：先写同目录临时文件并 fsync，再用 os.replace 一步替换——
    中途失败不会留下半截配置。
    """
    if not overwrite:
        return write_initial_config(path, venue)
    import shutil
    from .platform import to_long_path, write_bytes_atomic
    target = os.path.abspath(path)
    long_target = to_long_path(target)
    data = (json.dumps(venue, ensure_ascii=False, indent=2) + "\n").encode(
        "utf-8")
    # 先备份旧配置：写坏时用户还有退路。
    if os.path.isfile(long_target):
        try:
            shutil.copy2(long_target, to_long_path(target + ".bak"))
        except OSError:
            pass
    write_bytes_atomic(target, data, exclusive=False)


def write_initial_config(path, venue):
    """独占创建配置，绝不覆盖已有文件；异常时不留下半文件。"""
    from .platform import write_bytes_atomic
    target = os.path.abspath(path)
    data = (json.dumps(venue, ensure_ascii=False, indent=2) + "\n").encode(
        "utf-8")
    write_bytes_atomic(target, data, exclusive=True)


# ---------------------------------------------------------------- 配置模式页面
#
# 配置模式复用 scam/ui 的唯一一套前端：本模块只把入口页标记成 setup、提供
# 配置模式需要的开关与预填值，并保留原有的令牌校验与原子写配置逻辑。
# 页面本体（HTML/CSS/JS）不在这里出现。

def setup_index_html(token):
    """入口页 + setup 标记；页面文件缺失时返回 None（由调用方给错误页）。"""
    from . import ui_assets
    page = ui_assets.index_html()
    if not page:
        return None
    import html as html_lib
    attrs = (' data-mode="setup" data-setup-token="%s"'
             % html_lib.escape(str(token), quote=True))
    marker = '<html lang="zh-CN"'
    if marker in page:
        return page.replace(marker, marker + attrs, 1)
    return page.replace("<html", "<html" + attrs, 1)


def _config_folder(state):
    source = state.recovery_source or state.config_path
    if not source:
        return None
    return os.path.dirname(os.path.abspath(str(source)))


def setup_mode_payload(state):
    """配置模式的只读信息：不含密钥，也不回显配置文件的绝对路径。"""
    from .cloud_presets import VERIFIED_AT, public_presets
    from .model_registry import BUNDLED_DETECTOR_REF
    from .win11_launcher import bundled_model_path
    prefill = prefill_from_venue(state.existing_venue)
    if state.reconfigure and isinstance(state.existing_venue, dict):
        l3 = state.existing_venue.get("l3")
        if isinstance(l3, dict):
            prefill = dict(prefill)
            prefill["key_saved"] = bool(
                l3.get("api_key_ref") or l3.get("key_env"))
    folder = _config_folder(state)
    return {
        "mode": "setup",
        "recovery": state.recovery_source is not None,
        "reconfigure": bool(state.reconfigure),
        "ffmpeg_available": bool(state.ffmpeg_available),
        "default_model": state.default_model_path or "",
        "default_model_ref": (BUNDLED_DETECTOR_REF
                              if state.default_model_path
                              and state.default_model_path == bundled_model_path()
                              else ""),
        "next_url": state.handoff_url or "",
        "config_dir_available": bool(folder and os.path.isdir(folder)),
        "prefill": prefill,
        "presets": public_presets(),
        "preset_verified_at": VERIFIED_AT,
    }


def _main_ready(url):
    """主界面是否已就绪；任何异常都按未就绪处理，绝不假装成功。"""
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=1.0) as response:
            if int(getattr(response, "status", 200)) != 200:
                return False
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return False
    return isinstance(payload, dict) and payload.get("ready") is True


def _published_workbench_url(state):
    """读 runtime.json：工作台**绑定成功后**发布的实际地址。

    返回 (url, pid)。文件缺失/损坏/不属于本次进程时返回 (None, None)。
    为什么必须重读而不是用启动前的猜测值：向导打开到工作台真正绑定之间
    隔着用户填表的整段时间，期间候选端口可能被别人占用，工作台会顺延；
    固定旧地址会轮询到占用方（或一直等不到）。pid 校验确保只认本次实例，
    工作台启动失败时绝不会把页面带到占用者那边。
    """
    root = getattr(state, "runtime_root", None)
    if not root:
        return None, None
    try:
        import json as _json
        import os as _os
        data = _json.loads(open(
            _os.path.join(str(root), "storage", "runtime.json"),
            encoding="utf-8").read())
        pid = int(data["pid"]); host = data["host"]; port = int(data["port"])
    except (OSError, ValueError, KeyError, TypeError):
        return None, None
    if host != "127.0.0.1" or not (0 < port < 65536):
        return None, None
    expected = getattr(state, "expected_pid", None)
    if expected is not None and pid != expected:
        # runtime.json 属于别的进程（如占用端口的旧实例）：不是本次工作台。
        return None, None
    return "http://%s:%d/" % (host, port), pid


def _handoff_watcher(state):
    """保存后等待主服务就绪；页面轮询 /api/setup/handoff 取这个结果。

    第 37 轮：地址不再用启动前的猜测值，而是每轮重读 runtime.json
    （工作台绑定成功后发布）并校验 pid 归属，只认本次实例。
    """
    deadline = time.monotonic() + max(5.0, float(state.handoff_seconds))
    # 兼容：没有 runtime_root 的调用方（旧测试/旧外壳）保持旧语义——
    # 只轮询传入的 handoff_url；给了 runtime_root 才走发布地址。
    fallback = None if getattr(state, "runtime_root", None) else (
        str(state.handoff_url or ""))
    while time.monotonic() < deadline:
        base, _pid = ((fallback, None) if fallback
                      else _published_workbench_url(state))
        if base:
            ready_url = (base if base.endswith("/") else base + "/") + "api/ready"
            if _main_ready(ready_url):
                # 成功：把**实际**地址写给页面（覆盖启动前的猜测值）。
                state.handoff_url = base
                state.handoff_ready.set()
                # 第 39 轮：就绪后保持有界可查窗口，不再固定 3 秒；
                # 页面可能已进入手动重试，用户要过一会儿才点立即进入。
                state.handoff_ready_at = time.monotonic()
                time.sleep(float(getattr(state, 'handoff_hold_s', 3.0)))
                state.handoff_expired.set()
                break
        time.sleep(0.15)
    # 第 39 轮：无论成功与否，过期后都要让页面能明确知道。
    if not state.handoff_expired.is_set():
        state.handoff_expired.set()
    state.handoff_done.set()


def _serve_handoff(server, state):
    """保存后继续服务，直到页面跳转或主界面迟迟不就绪。"""
    server.timeout = 0.2
    threading.Thread(target=_handoff_watcher, args=(state,),
                     name="win11-setup-handoff", daemon=True).start()
    try:
        while not state.handoff_done.is_set():
            server.handle_request()
    finally:
        server.server_close()


def _policy_view(policy):
    """策略的只读视图：只暴露界面需要的字段，不含任何密钥。"""
    policy = policy if isinstance(policy, dict) else {}
    requirements = policy.get("requirements")
    if not isinstance(requirements, list):
        requirements = []
    return {"role": policy.get("role") or "guard",
            "requirements": [str(item) for item in requirements],
            "venue_note": policy.get("venue_note")}


def l3_view(venue):
    """给工作台配置面板用的只读视图。**绝不包含密钥值。**

    返回值刻意区分"有密钥"与"密钥内容"：前者用于界面提示，
    后者任何接口都不返回。
    """
    l3 = (venue or {}).get("l3") or {}
    if not isinstance(l3, dict):
        l3 = {}
    ref = l3.get("api_key_ref") or l3.get("key_env")
    has_key = False
    if l3.get("api_key_ref"):
        try:
            from .secrets import has_secret
            has_key = bool(has_secret(l3["api_key_ref"]))
        except Exception:  # noqa: BLE001
            has_key = False
    elif l3.get("key_env"):
        has_key = bool(os.environ.get(str(l3["key_env"])))
    return {
        "enabled": l3.get("enabled") is True,
        "provider": l3.get("provider") or "local",
        "channel": l3.get("channel") or "transformers",
        "model_path": l3.get("model_path"),
        "base_url": l3.get("base_url"),
        "model": l3.get("model"),
        "cloud_max_calls_per_hour": l3.get("cloud_max_calls_per_hour"),
        "cloud_max_calls_per_day": l3.get("cloud_max_calls_per_day"),
        "fallback_after_failures": l3.get("fallback_after_failures"),
        "fallback_cooldown_s": l3.get("fallback_cooldown_s"),
        "structured": l3.get("structured") is not False,
        "narrative": l3.get("narrative") is True,
        "onset_frames": l3.get("onset_frames") or 3,
        "policy": _policy_view(l3.get("policy")),
        "vision_capable": l3.get("vision_capable") is True,
        "image_upload_consent": l3.get("image_upload_consent") is True,
        # 只回是否存在，不回值。
        "has_api_key": has_key,
        "key_ref": ref,
    }


def apply_l3_update(venue, patch, *, camera_id=None):
    """把界面提交的 l3 改动合并进场所档案并校验；返回新档案。

    只允许改理解相关字段：相机来源、检测模型等由首次向导决定，
    这里拒绝越界字段，避免配置面板变成任意改写入口。
    """
    if not isinstance(venue, dict):
        raise SetupRejected("当前配置不可用")
    if not isinstance(patch, dict):
        raise SetupRejected("请求必须是对象")
    allowed = {"enabled", "provider", "model_path", "base_url", "model",
               "cloud_max_calls_per_hour", "cloud_max_calls_per_day",
               "fallback_after_failures", "fallback_cooldown_s",
               "vision_capable", "image_upload_consent", "api_key",
               "structured", "narrative", "policy", "onset_frames",
               # 新增（界面可配）：云端协议 / 重试 / 本地装载器 / 精度
               "protocol", "max_attempts", "retry_after_cap",
               "channel", "dtype"}
    unknown = sorted(set(patch) - allowed)
    if unknown:
        raise SetupRejected("不支持的字段：%s" % (", ".join(unknown),))
    updated = json.loads(json.dumps(venue))
    l3 = dict(updated.get("l3") or {})
    raw_key = patch.get("api_key")
    # 界面提交的数字是文本：与首次向导同口径转换，
    # 否则校验会以"必须为正整数"拒绝，用户以为是自己填错。
    numeric = ("cloud_max_calls_per_hour", "cloud_max_calls_per_day",
               "fallback_after_failures", "onset_frames")
    for key, value in patch.items():
        if key == "api_key":
            continue
        if key in numeric and isinstance(value, str):
            text = value.strip()
            if not text:
                l3.pop(key, None)
                continue
            if not text.isdigit():
                raise SetupRejected("%s 必须为正整数" % (key,))
            value = int(text)
        if value is None or value == "":
            l3.pop(key, None)
        else:
            l3[key] = value

    # 密钥仍只进本机密钥存储，档案里留引用名。
    if isinstance(raw_key, str) and raw_key.strip():
        ref = "cloud-%s" % (camera_id or "default",)
        from .secrets import set_secret
        if not set_secret(ref, raw_key):
            raise SetupRejected("密钥保存失败，请检查本机数据目录权限")
        l3["api_key_ref"] = ref
    # 有引用名后就不再保留环境变量名：两个来源并存会让"到底用哪个"
    # 变成隐式规则，运维排查时容易看错。必须放在设置引用名之后。
    if l3.get("api_key_ref"):
        l3.pop("key_env", None)
    updated["l3"] = l3
    from .config import validate_venue
    errors = validate_venue(updated)
    if errors:
        raise SetupRejected("；".join(errors))
    return updated


def prefill_from_venue(venue):
    """把已有场所档案转成表单预填值。**绝不包含密钥。**

    只回填"用户需要看到并可能修改"的字段；密钥永远不回显——
    留空即表示沿用已保存的那一个。
    """
    if not isinstance(venue, dict):
        return {}
    # 没有任何相机与理解配置时没什么可预填的，返回空字典让页面保持默认。
    if not venue.get("cameras") and not venue.get("l3"):
        return {}
    cameras = venue.get("cameras") or []
    camera = cameras[0] if cameras else {}
    detector = camera.get("detector") or {}
    l3 = venue.get("l3") or {}
    policy = l3.get("policy") if isinstance(l3.get("policy"), dict) else {}
    reqs = policy.get("requirements") if isinstance(policy.get("requirements"), list) else []
    notify = venue.get("notify") if isinstance(venue.get("notify"), dict) else {}
    out = {
        "camera_id": camera.get("id"),
        "name": camera.get("name"),
        "source": camera.get("source"),
        "source_kind": camera.get("source_kind"),
        "monitor_only": (detector.get("engine") in (None, "none")
                         and not detector.get("model")),
        # 第 38 轮：回填相机**当前使用的**检测模型路径。此前不回填，
        # 页面 resetFromInfo 只会用随包默认模型填充——用户只改个名字，
        # 保存时自定义模型就被默认模型换掉；环境没有随包模型时更会
        # 直接提交"仅预览"，把检测关掉。
        "detector_model": detector.get("model") or "",
        # 第 46 轮：回填已保存的检测类别，否则编辑时类别框为空，
        # 保存会走"沿用权重默认"，把用户选的 car/dog 悄悄改回 person。
        "detector_classes": list(detector.get("classes") or ()),
        "record_enabled": camera.get("record_enabled") is True,
        # 第 38 轮：单路录像（相机）与场所录像（venue.recording）分开回填。
        # 此前只回填相机级，页面保存时却拿它更新场所级开关——相机 A
        # 单独关录像时，给 A 改个名就会把整个场所的录像关掉。
        "venue_record_enabled": (
            (venue.get("recording") or {}).get("enabled") is True
            if isinstance(venue.get("recording"), dict) else None),
        "record_retention_days": (
            (venue.get("recording") or {}).get("retention_days")
            if isinstance(venue.get("recording"), dict) else None),
        "l3_enabled": l3.get("enabled") is True,
        "l3_provider": l3.get("provider") or "local",
        "l3_channel": l3.get("channel") or "transformers",
        "l3_base_url": l3.get("base_url"),
        "l3_model": l3.get("model"),
        "l3_model_path": l3.get("model_path"),
        "onset_frames": l3.get("onset_frames"),
        "policy_venue_note": policy.get("venue_note"),
        "policy_requirements": list(reqs),
        "notify_push": notify.get("push"),
        "cloud_base_url": l3.get("base_url"),
        "cloud_model": l3.get("model"),
        "cloud_fallback_model": l3.get("model_path"),
        "cloud_max_hour": l3.get("cloud_max_calls_per_hour"),
        "cloud_max_day": l3.get("cloud_max_calls_per_day"),
        "can_vision": l3.get("vision_capable") is True,
    }
    return {k: v for k, v in out.items() if v not in (None, "")}


def _file_digest(path):
    # 档案字节摘要；读不到返回 None（表示打开时没有可比对的基线）。
    try:
        with open(path, "rb") as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return None


class SetupState:
    def __init__(self, config_path, token, *, default_model_path=None,
                 ffmpeg_available=True, recovery_source=None,
                 existing_venue=None, reconfigure=False,
                 handoff_url=None, handoff_seconds=120.0,
                 runtime_root=None, expected_pid=None):
        self.config_path = config_path
        self.token = token
        # 编辑模式：预填已有配置并允许覆盖保存。
        # 默认 False，首次配置的"绝不覆盖"语义完全不变。
        self.existing_venue = existing_venue
        self.reconfigure = bool(reconfigure)
        # 第 47 轮：记下向导打开时磁盘档案的字节摘要。保存前比对，
        # 若期间被别的写入方改过就拒绝覆盖——否则「向导打开后管理员用
        # 配置工具给相机 B 加了规则、向导里只改 A 的名字」会把 B 的新规则
        # 从生效档案里抹掉。原子替换只保证写完整，不保证没覆盖别人的改动。
        self.opened_digest = _file_digest(config_path) if reconfigure else None
        self.default_model_path = default_model_path
        self.ffmpeg_available = ffmpeg_available
        self.saved = threading.Event()
        self.recovery_source = recovery_source
        self.saved_config_path = None
        # 保存后把同一个浏览器窗口切到主界面：只在本机服务可用时轮询。
        self.handoff_url = handoff_url
        self.handoff_seconds = float(handoff_seconds)
        self.handoff_ready = threading.Event()
        self.handoff_done = threading.Event()
        # 第 39 轮：就绪后的可查窗口；过期置位，页面据此明确提示。
        self.handoff_expired = threading.Event()
        self.handoff_hold_s = 30.0
        self.handoff_ready_at = None
        # 第 37 轮：工作台实际地址由绑定成功后发布的 runtime.json 提供；
        # expected_pid 用于只认本次实例（防止跳到端口占用者）。
        self.runtime_root = runtime_root
        self.expected_pid = expected_pid
        if not handoff_url:
            self.handoff_done.set()


@dataclass(frozen=True)
class SetupOutcome:
    configured: bool
    config_path: object = None


def create_alternate_config(source, payload):
    # Lazy import avoids the recovery service's setup-validation dependency.
    from .win11_recovery import create_alternate_config as create
    return create(source, payload)


class SetupHandler(BaseHTTPRequestHandler):
    server_version = "SemanticCameraSetup/1"

    def log_message(self, format_, *args):
        return

    def _headers(self, status, content_type, length, *, html_page=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if html_page:
            # 页面与资源同源；截图以 data: 展示；不允许任何外部连接。
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                "script-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                "connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()

    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def _send_html(self, status, text):
        body = str(text).encode("utf-8")
        self._headers(status, "text/html; charset=utf-8", len(body),
                      html_page=True)
        self.wfile.write(body)

    def _serve_index(self):
        page = setup_index_html(self.server.state.token)
        if page is None:
            # 纯文本错误页：这里不内联任何 HTML/CSS/JS。
            body = "界面文件缺失，请重新安装。".encode("utf-8")
            self._headers(500, "text/plain; charset=utf-8", len(body))
            self.wfile.write(body)
            return
        self._send_html(200, page)

    def _serve_static(self, relative):
        from . import ui_assets
        content, full = ui_assets.read_bytes(relative)
        if content is None:
            self._json({"error": "asset not found"}, 404)
            return
        self._headers(200, ui_assets.mime_for(full), len(content))
        self.wfile.write(content)

    def _handoff_state(self):
        state = self.server.state
        return {"saved": state.saved.is_set(),
                "ready": bool(state.handoff_url) and state.handoff_ready.is_set(),
                "url": state.handoff_url or "",                # 第 39 轮：告诉页面会话是否已过期（服务即将关闭）。
                "expired": state.handoff_expired.is_set(),
                "hold_s": state.handoff_hold_s}

    def do_GET(self):
        from . import ui_assets
        path = urlsplit(self.path).path
        if path in ("/", "/index.html", "/ui", "/ui/"):
            self._serve_index()
            return
        if path in ("/icons.svg", "/favicon.svg"):
            self._serve_static("assets" + path)
            return
        if path.startswith(("/assets/", "/js/")):
            relative = ui_assets.static_path(path)
            if not relative:
                self._json({"error": "asset not found"}, 404)
                return
            self._serve_static(relative)
            return
        if path == "/api/mode":
            self._json(setup_mode_payload(self.server.state))
            return
        if path == "/api/setup/handoff":
            self._json(self._handoff_state())
            return
        if path == "/api/setup/local-engines":
            from .local_engine_probe import probe_local_engines
            self._json(probe_local_engines())
            return
        self._json({"error": "not found"}, 404)

    def _write_venue(self, venue):
        """按会话模式写配置：编辑模式原子替换，首次模式独占创建。"""
        overwrite = getattr(self.server.state, "reconfigure", False)
        write_config_atomic(self.server.state.config_path, venue,
                            overwrite=overwrite)

    def _drain_body(self):
        """把请求体读掉再返回。

        提前返回 404/415 时不读请求体，客户端可能还在发送数据，
        连接会被直接中止（实测偶发 ConnectionAborted）。
        读掉一个有界长度即可让连接正常收尾。
        """
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if 0 < length <= _MAX_BODY:
            try:
                self.rfile.read(length)
            except OSError:
                pass

    def _handle_test(self, payload):
        kind = str(payload.get("source_kind") or "rtsp")
        source = payload.get("source")
        try:
            cleaned = _clean_source(kind, source)
        except ValueError as error:
            reasons = (["unsupported"] if kind not in ("rtsp", "file", "camera")
                       else ["unreachable"])
            self._json({"ok": False, "reasons": reasons,
                        "error": str(error)}, 400)
            return
        try:
            from . import camera_probe
            result = camera_probe.probe_camera(kind, cleaned, timeout_s=15.0)
        except Exception:  # noqa: BLE001
            result = {"ok": False, "reasons": ["unreachable"]}
        if not isinstance(result, dict):
            result = {"ok": False, "reasons": ["unreachable"]}
        self._json(result)

    def _handle_open_folder(self):
        folder = _config_folder(self.server.state)
        if not folder or not os.path.isdir(folder):
            self._json({"ok": False, "reason": "missing"}, 404)
            return
        try:
            import sys
            if os.name == "nt":
                os.startfile(folder)  # noqa: S606  (Windows 桌面客户端)
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(
                    ["open", folder],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                )  # noqa: S603
            else:
                self._json({"ok": False, "reason": "unsupported"}, 400)
                return
        except OSError:
            self._json({"ok": False, "reason": "open_failed"}, 500)
            return
        self._json({"ok": True})

    def _merge_existing_key(self, payload):
        """编辑模式且未填新密钥时，沿用已保存的引用名（不回显给页面）。"""
        state = self.server.state
        if not state.reconfigure or not isinstance(state.existing_venue, dict):
            return payload
        l3 = payload.get("l3")
        if not isinstance(l3, dict) or l3.get("provider") != "cloud":
            return payload
        raw_key = l3.get("api_key")
        if isinstance(raw_key, str) and raw_key.strip():
            return payload
        if l3.get("key_env"):
            return payload
        ref = (state.existing_venue.get("l3") or {}).get("api_key_ref")
        if not ref:
            return payload
        merged = dict(payload)
        merged["l3"] = dict(l3)
        merged["l3"]["api_key_ref"] = ref
        return merged

    @staticmethod
    def _detector_readiness(venue):
        """保存后逐相机的运行可用性（不抛异常、不阻断保存）。

        与值守入口共用 detector_factory.plan_detector 的同一套判定，
        因此"保存时说能跑"与"启动时真能跑"不会各说一套。
        """
        try:
            from .detector_config import (render_scope_for_ui,
                                          verify_after_save)
        except Exception:  # noqa: BLE001
            return []
        rows = []
        for camera in (venue.get("cameras") or ()):
            if not isinstance(camera, dict):
                continue
            det = camera.get("detector") or {}
            model = det.get("model")
            row = {"camera": camera.get("id")}
            if det.get("engine") == "none" or not model:
                row.update({"state": "monitor_only", "ready": False,
                            "message": "仅预览：未启用检测器"})
                rows.append(row)
                continue
            try:
                classes = det.get("classes") or ["person"]
                readiness = verify_after_save(model, classes)
                row.update(readiness)
                row["scope"] = render_scope_for_ui(model, classes)
            except Exception:  # noqa: BLE001
                row.update({"state": "unverified", "ready": False,
                            "message": "模型尚未验证"})
            rows.append(row)
        return rows

    def _handle_save(self, payload):
        state = self.server.state
        # 兜底：任何分支都要能安全引用 venue（恢复/新建/编辑）。
        venue = {"cameras": []}
        try:
            if state.recovery_source is not None:
                result = create_alternate_config(state.recovery_source, payload)
                state.saved_config_path = result.candidate_path
                # 第 47 轮：恢复分支也要给出 venue，供保存响应里的
                # "检测是否就绪"使用；读不到就退回空档案（不阻断保存）。
                try:
                    from .config import load_venue as _load_venue
                    venue = _load_venue(state.saved_config_path)
                except Exception:  # noqa: BLE001
                    venue = {"cameras": []}
            else:
                edited = self._merge_existing_key(payload)
                if state.reconfigure:
                    # 编辑模式必须拿到可读的原档案：读不到就明确拒绝，
                    # 绝不能退回首次创建逻辑再覆盖——那等于拿一份默认配置
                    # 悄悄替换用户的现场配置（原文件字节必须保持不变）。
                    if not isinstance(state.existing_venue, dict):
                        raise SetupRejected(
                            "编辑保存失败：原配置档案不可读 E-W11-004；"
                            "已保留原文件，未做任何修改")
                    # 第 47 轮：先确认磁盘档案没被别的写入方改过。
                    # 原子替换只保证文件写完整，不保证没覆盖别人的改动：
                    # 向导打开后管理员用配置工具给相机 B 加了规则，向导里
                    # 只改 A 的名字，整份替换会把 B 的新规则抹掉。
                    current = _file_digest(state.config_path)
                    if (state.opened_digest is not None
                            and current is not None
                            and current != state.opened_digest):
                        raise SetupRejected(
                            "保存失败：配置档案在向导打开后已被修改（E-W11-005）。"
                            "已保留磁盘上的新版本，请关闭向导后重新打开再编辑。")
                    # 在原档案上只更新目标摄像头与改过的字段，
                    # 其余摄像头、场所级配置与未展示字段原样保留。
                    venue = merge_venue_for_edit(state.existing_venue, edited)
                else:
                    # 首次配置：仍按最小档案整体创建。
                    venue = build_initial_venue(edited)
                self._write_venue(venue)
                state.saved_config_path = state.config_path
        except FileExistsError:
            self._json({"error": "配置已经存在，未做覆盖"}, 409)
            return
        except (ValueError, OSError, RuntimeError, json.JSONDecodeError) as error:
            if isinstance(error, SetupRejected):
                # 校验文案由本模块自己产出（固定中文），不含外部输入原文
                self._json({"error": str(error)}, 400)
            else:
                # 其它异常原文（可能夹带路径/凭据）不得进入浏览器
                self._json({"error": "保存失败（错误码 E-W11-003）："
                                    "请重试，或改用本机已有模型 / 勾选“仅预览、不告警”"}, 400)
            return
        state.saved.set()
        # 第 47 轮：保存成功 != 运行可用。允许"先填路径、后放模型"，
        # 但必须如实告诉用户模型是否已验证，不能让界面显示"检测已就绪"。
        self._json({"ok": True,
                    "detector": self._detector_readiness(venue)})
        if getattr(self.server, "shutdown_on_saved", True):
            threading.Thread(target=self.server.shutdown, daemon=True).start()

    def do_POST(self):
        path = urlsplit(self.path).path
        if path not in ("/api/setup", "/api/setup/test",
                        "/api/setup/open-folder"):
            self._drain_body()
            self._json({"error": "not found"}, 404)
            return
        if not secrets.compare_digest(
                self.headers.get("X-Setup-Token", ""), self.server.state.token):
            self._drain_body()
            self._json({"error": "设置会话已失效，请重新启动"}, 403)
            return
        if path != "/api/setup/open-folder":
            content_type = self.headers.get("Content-Type", "").split(
                ";", 1)[0].strip()
            if content_type != "application/json":
                self._drain_body()
                self._json({"error": "只接受 JSON"}, 415)
                return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length < 0 or length > _MAX_BODY:
            self._json({"error": "请求大小非法"}, 413)
            return
        raw = self.rfile.read(length) if length else b""
        if path == "/api/setup/open-folder":
            self._handle_open_folder()
            return
        try:
            payload = json.loads(raw) if raw else None
        except (ValueError, json.JSONDecodeError):
            self._json({"error": "请求格式非法"}, 400)
            return
        if not isinstance(payload, dict):
            self._json({"error": "请求必须是对象"}, 400)
            return
        if path == "/api/setup/test":
            self._handle_test(payload)
            return
        self._handle_save(payload)


class SetupServer(ThreadingHTTPServer):
    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def __init__(self, state):
        self.state = state
        super().__init__(("127.0.0.1", 0), SetupHandler)
        self.daemon_threads = True


def run_first_use_setup(config_path, browser_opener=open_browser, *,
                        default_model_path=None, ffmpeg_available=None,
                        stop_event=None, recovery_source=None,
                        reconfigure=False, existing_venue=None,
                        handoff_url=None, handoff_seconds=120.0,
                        runtime_root=None, expected_pid=None):
    """运行一次本机设置会话；保存成功返回 True，中断/失败返回 False。

    default_model_path：发行包随附模型的绝对路径（预填；用户仍可清空改用预览模式）。
    ffmpeg_available：显式告知录像能力，None 时按本机探测；缺失不阻断预览与告警。
    stop_event：桌面壳请求停止时置位；向导不等待保存，正常关闭临时 HTTP 服务。
    handoff_url：主界面地址。给出时保存后临时服务继续存活，页面轮询到主界面
    就绪后自行在同一个浏览器窗口跳转；不给时保持旧行为（保存即关闭）。
    """
    if ffmpeg_available is None:
        from .platform import find_ffmpeg
        ffmpeg_available = find_ffmpeg() is not None
    token = secrets.token_urlsafe(32)
    if reconfigure and existing_venue is None and os.path.isfile(config_path):
        # 编辑模式默认自己读一遍当前配置，调用方不必重复加载。
        try:
            # 第 47 轮：与运行时同一读取口径（容忍 BOM）。
            from .config import read_venue_json
            existing_venue = read_venue_json(config_path)
        except (OSError, ValueError):
            existing_venue = None
    state = SetupState(os.path.abspath(config_path), token,
                       default_model_path=default_model_path,
                       ffmpeg_available=ffmpeg_available,
                       recovery_source=recovery_source,
                       existing_venue=existing_venue,
                       reconfigure=reconfigure,
                       handoff_url=handoff_url,
                       handoff_seconds=handoff_seconds,
                       runtime_root=runtime_root,
                       expected_pid=expected_pid)
    try:
        server = SetupServer(state)
    except OSError as error:
        # 异常原文可能夹带路径或端口细节：只报固定错误码。
        from .win11_launcher import report_error
        report_error("E-W11-002")
        return False
    # handle_request 轮询才能在保存后决定"关闭"还是"交给交接线程"；
    # shutdown() 只对 serve_forever 有效，这里不使用。
    server.shutdown_on_saved = False
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"[Win11] {'配置修改向导' if reconfigure else '首次接入向导'}: {url}")
    if not ffmpeg_available:
        print("[Win11] 录像/片段导出不可用：未找到 ffmpeg（预览与告警不受影响）")
    keep_open = False
    try:
        browser_opener(url)
        server.timeout = 0.2
        if stop_event is None:
            while not state.saved.is_set():
                server.handle_request()
        else:
            while not state.saved.is_set() and not stop_event.is_set():
                server.handle_request()
        keep_open = (stop_event is None and state.saved.is_set()
                     and bool(state.handoff_url))
    except KeyboardInterrupt:
        return False
    finally:
        if not keep_open:
            server.server_close()           # 释放临时端口（不等用户保存）
    if keep_open:
        # 主运行时必须在本次调用返回后才启动；因此让临时服务在后台继续
        # 服务一个很短的交接窗口，页面轮询到主界面就绪后自行跳转。
        threading.Thread(target=_serve_handoff, args=(server, state),
                         name="win11-setup-handoff", daemon=True).start()
    if recovery_source is not None:
        return SetupOutcome(state.saved.is_set(), state.saved_config_path)
    return state.saved.is_set()
