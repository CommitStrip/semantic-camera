"""convergence_factory.py —— Win11 收敛主链的装配、策略构建与基线初始化。"""

from __future__ import annotations

import os
import sys
import threading
import time

from .detector_base import DEFAULT_PERSON_CLASSES

#: 新版本创建配置时写入的策略默认标记。
POLICY_DEFAULTS_KEY = "policy_defaults"

#: 旧配置沿用 guard 时的提示语。
LEGACY_GUARD_NOTICE = (
    "此配置由旧版本创建、未填写角色，沿用旧版默认「安防（guard）」行为；"
    "如需改为中性观察，请在策略里显式设置 role=generic。")

#: 没有任何保留配置时事件保留的天数。
DEFAULT_EVENT_RETENTION_DAYS = 30

L2_SUPPORTED_BACKENDS = ("unlimited-svg", "relsgg", "legacy")
_L3_PERF_KEYS = ("dtype", "precision_mode", "attention_implementation",
                 "vision_chunk_size")
_GATED_LAYERS = ("l2", "l4", "superres", "habituation")


class L2ConfigError(ValueError):
    """L2 配置本身有错（与运行环境缺模型区分）。"""


def _conv_attr(name, fallback):
    mod = sys.modules.get("scam.win11_convergence")
    return getattr(mod, name, fallback) if mod is not None else fallback


def _enhancement_should_assemble(venue):
    """四层是否装配：新配置默认装配，旧配置保持原行为。"""
    cfg = venue.get("enhancement") or {}
    enabled = cfg.get("enabled")
    if enabled is False:
        return False, "explicit_disable", None
    if enabled is True:
        return True, "explicit_enable", None
    if (venue.get("l2") or {}).get("enabled") is True:
        return True, "l2_enabled", None
    if venue.get(POLICY_DEFAULTS_KEY) == "generic":
        return True, "default_assembled", None
    notice = ("此配置由旧版本创建，增强链保持原行为（不装配）。"
              "如需启用四层，请在配置里写 enhancement.enabled=true。")
    return False, "legacy_not_assembled", notice


def _build_enhancement(venue):
    """构造增强流水线（装配与发布门禁分离）。"""
    assemble, _reason, notice = _enhancement_should_assemble(venue)
    if not assemble:
        if notice:
            print("[convergence] " + notice)
        return None
    cfg = venue.get("enhancement") or {}
    evaluation_only = cfg.get("evaluation_mode") is True
    publish_gated = False
    if not evaluation_only:
        try:
            from .enhancement_gate import require_evidence
            require_evidence("l4", cfg.get("evidence"),
                             video_path=cfg.get("baseline_video"))
        except Exception as exc:  # noqa: BLE001
            publish_gated = True
            print("[convergence] 增强链已装配，但 L4 未通过收益裁决"
                  "（publish_gated）：%s" % (exc,))
    else:
        print("[convergence] 增强层处于评估模式：仅用于对照测量，不解除生产门禁")

    from .p3_fusion_runner import make_l4_fuser
    from .p3_pipeline import EnhancementPipeline
    from .slow_path import L1Budget

    stages = {}

    def _stage_for(context):
        event = context.get("event") or {}
        camera_id = event.get("camera_id")
        run_id = event.get("run_id")
        if not camera_id or not run_id:
            return None
        key = (camera_id, run_id)
        stage = stages.get(key)
        if stage is None:
            from .win11_l4 import L4Stage
            stage = L4Stage(camera_id, run_id, "convergence-v1")
            stages[key] = stage
        return stage

    def fuse(context, relations, summary=None):
        stage = _stage_for(context)
        if stage is None:
            return None
        return make_l4_fuser(stage, config_version="convergence-v1")(
            context, relations, summary)

    l2_runner = _conv_attr("_build_l2_runner", _build_l2_runner)(venue)
    pipeline = EnhancementPipeline(
        enabled=True, l2_runner=l2_runner, l3_runner=None,
        l4_fuser=fuse, evaluation_only=evaluation_only)
    pipeline.publish_gated = bool(publish_gated)
    pipeline.crop_hook = _build_crop_hook(venue)
    l3_cfg = venue.get("l3") or {}
    l2_cfg = venue.get("l2") or {}
    pipeline.budget = L1Budget(
        max_frames=int(l3_cfg.get("onset_frames") or 3),
        max_crops=int(l2_cfg.get("max_crops_per_event") or 2),
        crop_max_side=int(l3_cfg.get("crop_max_side") or 512),
        l2_budget_s=l2_cfg.get("timeout_s"))
    return pipeline


def _cache_reuse_switch(l3_cfg, venue):
    """缓存复用资格开关（三态：显式布尔 → 按它；新配置默认关闭；旧配置默认开启）。"""
    l3_cfg = l3_cfg if isinstance(l3_cfg, dict) else {}
    venue = venue if isinstance(venue, dict) else {}
    confirmation = l3_cfg.get("confirmation")
    if not isinstance(confirmation, dict):
        confirmation = ((venue.get("l3") or {}).get("confirmation")
                        if isinstance(venue.get("l3"), dict) else {})
    if isinstance(confirmation, dict):
        explicit = confirmation.get("cache_reuse_enabled")
        if isinstance(explicit, bool):
            return explicit
    return venue.get(POLICY_DEFAULTS_KEY) != "generic"


def _build_policy_config(l3_cfg, venue=None, event_db=None):
    """组装分层策略配置。"""
    l3_cfg = l3_cfg or {}
    venue = venue or {}
    policy_cfg = l3_cfg.get("policy") or venue.get("policy") or {}
    role = policy_cfg.get("role")
    requirements = policy_cfg.get("requirements") or []
    memories = policy_cfg.get("memories") or []
    if policy_cfg.get("enabled") is False:
        return None
    base = {
        "requirements": list(requirements),
        "memories": list(memories),
        "venue_note": policy_cfg.get("venue_note"),
        "facts_db": policy_cfg.get("facts_db") or event_db,
        "max_facts": policy_cfg.get("max_facts") or 5,
    }
    is_new_config = venue.get(POLICY_DEFAULTS_KEY) == "generic"
    explicit_role_enabled = policy_cfg.get("role_enabled")
    role_enabled = (not is_new_config if explicit_role_enabled is None
                    else explicit_role_enabled)
    if role and explicit_role_enabled is not False:
        return dict(base, role=role, role_enabled=True)
    if not role_enabled:
        return dict(
            base, role=None, role_enabled=False,
            role_disabled_reason=("policy.role_enabled=false"
                                  if policy_cfg.get("role_enabled") is False
                                  else "new_config_default_off"))
    if is_new_config:
        return dict(base, role="generic", role_enabled=True)
    return dict(base, role="guard", role_enabled=True,
                legacy_role_default=True,
                legacy_notice=LEGACY_GUARD_NOTICE)


def _l2_local_snapshot_exists(repo_id):
    try:
        from huggingface_hub import try_to_load_from_cache
        hit = try_to_load_from_cache(repo_id, "model.pth")
    except Exception:  # noqa: BLE001
        return False
    return isinstance(hit, str) and os.path.isfile(hit)


def _build_relsgg_runner(l2_cfg):
    """RelateAnything（relsgg）后端：惰性加载，默认只用本地缓存。"""
    allow_download = l2_cfg.get("allow_download") is True
    holder = {}
    repo_id = l2_cfg.get("repo_id") or "maelic/relsgg-vits16plus"
    device = l2_cfg.get("device") or "cpu"
    topk = int(l2_cfg.get("topk") or 10)
    vocabulary = list(l2_cfg.get("vocabulary") or [])
    vocabulary_id = str(l2_cfg.get("vocabulary_id") or "relsgg")

    def runner(context):
        from .p3_l2 import L2Unavailable, run_l2
        from .p3_l2_relsgg import L2Unavailable as RelsggUnavailable
        from .p3_l2_relsgg import RelsggAdapter, load_model

        adapter = holder.get("adapter")
        if adapter is None:
            try:
                model = load_model(
                    repo_id=repo_id, device=device,
                    repo_path=l2_cfg.get("repo_path"),
                    allow_download=allow_download)
            except RelsggUnavailable as exc:
                raise L2Unavailable(str(exc)) from None
            adapter = RelsggAdapter(
                model=model, topk=topk,
                min_score=float(l2_cfg.get("min_score") or 0.0),
                min_pair_confidence=l2_cfg.get("min_pair_confidence"))
            holder["adapter"] = adapter
        frames = context.get("frames") or ()
        if not frames:
            raise L2Unavailable("l2_no_frame")
        boxes = context.get("l1_boxes_px") or []
        labels = context.get("l1_labels") or []
        confidences = context.get("l1_confidences") or None
        try:
            candidates, _rejected, scope = run_l2(
                adapter, frames[-1], boxes, labels, vocabulary,
                vocabulary_id=vocabulary_id, confidences=confidences,
                with_scope=True)
        except TypeError:
            candidates, _rejected, scope = run_l2(
                adapter, frames[-1], boxes, labels, vocabulary,
                vocabulary_id=vocabulary_id, with_scope=True)
        if isinstance(scope, dict):
            context["l2_scope"] = scope
        return candidates

    runner.backend_kind = "relsgg"
    return runner


def _crop_budget(venue):
    from .win11_l2_contract import L2Budget
    l2_cfg = venue.get("l2") or {}
    total = l2_cfg.get("max_crops_total")
    if total is None:
        return L2Budget()
    try:
        return L2Budget(max_crops_total=int(total))
    except Exception:  # noqa: BLE001
        return L2Budget()


def _recording_params(venue, camera):
    cfg = venue.get("recording") or {}
    from .config import effective_retention_days

    def pick(camera_key, venue_key, default):
        value = camera.get(camera_key)
        if value is None:
            value = cfg.get(venue_key)
        return default if value is None else value

    return {
        "segment_seconds": int(pick("record_segment_seconds",
                                    "segment_seconds", 600)),
        "retention_days": effective_retention_days(venue, camera),
        "cap_gb": pick("record_cap_gb", "cap_gb", None),
    }


def _event_retention(venue, cameras):
    from .config import effective_retention_days
    return {camera["id"]: effective_retention_days(venue, camera)
            for camera in cameras}


#: 能录像的来源类型。file 与 camera 同样支持——用户打开录像开关后，
#: 只要这台相机能出画面，就该留下录像，不该因为来源不是网络流而静默跳过。
_RECORDABLE_KINDS = ("rtsp", "file", "camera")


def _recording_root(venue, data_dir=None):
    cfg = venue.get("recording") or {}
    root = cfg.get("storage_root") or cfg.get("segments_root")
    if not root:
        return None
    root = str(root)
    if not os.path.isabs(root):
        base = data_dir or os.getcwd()
        # 相对路径的基准是"数据根"（events 库所在目录）。默认值写的是
        # storage/recordings，而基准目录本身已经叫 ...\storage，直接拼
        # 会得到 ...\storage\storage\recordings。这里把与基准同名的
        # 首段去掉：用户写 storage/recordings 或 recordings 都落在同一处。
        parts = [seg for seg in root.replace("\\", "/").split("/") if seg]
        if parts and parts[0].casefold() == os.path.basename(base).casefold():
            parts = parts[1:]
        root = os.path.join(base, *parts) if parts else base
    return os.path.normpath(root)


def _build_recorders(venue, cameras, *, data_dir=None):
    cfg = venue.get("recording") or {}
    if cfg.get("enabled") is not True:
        if [c.get("id") for c in cameras if c.get("record_enabled")]:
            print("[convergence] 相机要求录像但录像总开关未启用，分段录像关闭")
        return []
    root = _recording_root(venue, data_dir)
    if not root:
        print("[convergence] 录像已启用但未配置存储目录，分段录像保持关闭")
        return []
    try:
        from .recorder import SegmentRecorder
    except Exception as exc:  # noqa: BLE001
        print("[convergence] 分段录像组件不可用（%s）" % (type(exc).__name__,))
        return []
    recorders = []
    for camera in cameras:
        if camera.get("record_enabled") is not True:
            continue
        source = camera.get("source")
        if not source:
            continue
        kind = str(camera.get("source_kind") or "rtsp")
        # 三种来源都能录：网络流与视频文件走流拷贝，本机摄像头走设备编码。
        # 以前只放行 rtsp，于是"本机摄像头 + 打开录像"会被静默跳过，
        # 用户看到的是开关已开、回放却是空的。
        if kind not in _RECORDABLE_KINDS:
            print("[convergence] 相机 %s 的来源类型 %s 不支持录像，跳过"
                  % (camera.get("id"), kind))
            continue
        params = _recording_params(venue, camera)
        recorders.append(SegmentRecorder(
            camera.get("id"), source, storage_root=root,
            segment_seconds=params["segment_seconds"],
            retention_days=params["retention_days"],
            cap_gb=params["cap_gb"],
            fragmented=True, source_kind=kind))
    if not recorders:
        print("[convergence] 录像已启用但没有直播相机要求录像，分段录像未启动")
    return recorders


def _build_recording_hook(venue, cameras, *, data_dir=None):
    cfg = venue.get("recording") or {}
    if cfg.get("enabled") is not True:
        return None
    root = _recording_root(venue, data_dir)
    if not root:
        print("[convergence] 未配置录像存储目录，事件回看保持关闭")
        return None
    seconds = {camera.get("id"): _recording_params(venue, camera)["segment_seconds"]
               for camera in cameras}
    from .recording_refs import make_recording_hook
    return make_recording_hook(
        storage_root=root,
        segment_seconds_for=lambda camera_id: seconds.get(camera_id, 600))


def _observations_time_kind(observations):
    kind = None
    for item in observations:
        value = (item.get("time_kind") if isinstance(item, dict)
                 else getattr(item, "time_kind", None))
        if isinstance(value, str) and value:
            kind = value
    return kind or "host_receive"


def _build_crop_hook(venue):
    if (venue.get("l2") or {}).get("enabled") is not True:
        return None
    budget = _crop_budget(venue)
    max_records = int((venue.get("l2") or {}).get("max_crops_per_event") or 2)

    def hook(context, relations):
        from .p3_crop_stage import crop_stage
        frames = context.get("frames") or ()
        event = context.get("event") or {}
        camera_id = context.get("camera_id") or event.get("camera_id")
        if not frames or not camera_id or not context.get("store"):
            return None
        identity = {
            "camera_id": camera_id,
            "run_id": event.get("run_id"),
            "config_version": "convergence-v1",
            "frame_id": "evt:%s" % (event.get("event_id"),),
            "t_capture_ms": float(event.get("t_start") or 0.0) * 1000.0,
            "timestamp_kind": _observations_time_kind(
                context.get("observations") or ()),
        }
        model_inputs = context.setdefault("model_crops", [])
        summary = crop_stage(
            store=context.get("store"), event_id=context.get("event_id"),
            camera_id=camera_id, frame_bgr=frames[-1], identity=identity,
            candidates=relations,
            observations=context.get("observations") or (),
            budget=budget, max_records=max_records,
            model_inputs=model_inputs)
        error = summary.get("error")
        if error and error not in {"no_object_boxes"}:
            detail = summary.get("error_detail") or ""
            raise RuntimeError("crop_failed:" + str(error)
                               + (" | " + detail if detail else ""))
        return summary

    return hook


def _l2_assembly_decision(venue):
    """L2 是否尝试装配，返回 (decision, reason)。"""
    l2_cfg = venue.get("l2") or {}
    enabled = l2_cfg.get("enabled")
    if enabled is False:
        return "off", "explicit_disable"
    if enabled is True:
        return "try", "explicit_enable"
    if venue.get(POLICY_DEFAULTS_KEY) == "generic":
        return "off", "new_config_default_off"
    return "off", "legacy_not_enabled"


def _gate_problems_for_venue(venue):
    venue = venue or {}
    problems = []
    try:
        from .enhancement_gate import require_evidence
    except Exception as exc:  # noqa: BLE001
        return ["gate_import_failed:" + type(exc).__name__]
    for layer in _GATED_LAYERS:
        raw = venue.get(layer)
        section = raw if isinstance(raw, dict) else {}
        enabled = section.get("enabled") is True
        if not enabled and layer == "l2":
            decision, _reason = _l2_assembly_decision(venue)
            enabled = decision == "try"
        if not enabled:
            continue
        try:
            require_evidence(layer, section.get("evidence"),
                             video_path=section.get("baseline_video"))
        except Exception as exc:  # noqa: BLE001
            problems.append("%s:%s" % (layer, exc))
    return problems


def _build_l2_runner(venue):
    """构造 L2 关系推理；配置非法抛 L2ConfigError，缺失模型返回 None。"""
    l2_cfg = venue.get("l2") or {}
    decision, reason = _l2_assembly_decision(venue)
    if decision != "try":
        if reason == "legacy_not_enabled":
            print("[convergence] 旧配置未启用 L2 关系")
        return None
    backend = (l2_cfg.get("backend") or "").lower()
    repo_path = l2_cfg.get("repo_path")
    checkpoint = l2_cfg.get("checkpoint")
    if backend != "relsgg" and (repo_path or checkpoint):
        if not repo_path or not checkpoint:
            print("[convergence] l2.repo_path 与 l2.checkpoint 需成对给出")
            return None
        if not os.path.exists(repo_path) or not os.path.exists(checkpoint):
            print("[convergence] L2 模型文件不存在；L2 关系不可用")
            return None
        return _build_legacy_l2_runner(l2_cfg, repo_path, checkpoint)
    if backend == "legacy":
        raise L2ConfigError(
            "l2.backend='legacy' 但缺少 l2.repo_path 与 l2.checkpoint："
            "显式 legacy 后端必须成对给出这两个字段"
            "（或改用 backend='unlimited-svg' / 省略 backend）")
    if backend and backend not in L2_SUPPORTED_BACKENDS:
        raise L2ConfigError(
            "l2.backend=" + repr(backend) + " 不受支持；可选值："
            + ", ".join(L2_SUPPORTED_BACKENDS)
            + "（或省略 backend 走默认 unlimited-svg）")
    if backend == "relsgg":
        return _build_relsgg_runner(l2_cfg)
    return _build_unlimited_svg_runner(l2_cfg)


def _build_unlimited_svg_runner(l2_cfg):
    """ERNIE Unlimited-SVG（MIT）视觉结构增强后端。"""
    from .l2_unlimited_svg import UnlimitedSvgClient

    holder = {}
    output_mode = str(l2_cfg.get("output_mode") or "both").strip().lower()
    base_url = l2_cfg.get("base_url")
    model = l2_cfg.get("model") or "baidu/Unlimited-SVG"
    model_path = l2_cfg.get("model_path")
    # 密钥与 L3 同一套来源：本机密钥存储里的引用名，或环境变量名。
    # 档案里从不存密钥本体。
    api_key = None
    _ref = l2_cfg.get("api_key_ref") or l2_cfg.get("key_env")
    if _ref:
        try:
            from .secrets import get_secret
            api_key = get_secret(str(_ref)) or None
        except Exception:  # noqa: BLE001
            api_key = None
        if not api_key:
            api_key = os.environ.get(str(_ref)) or None
    timeout_s = float(l2_cfg.get("timeout_s") or 30.0)
    max_tokens = int(l2_cfg.get("max_tokens") or 4096)

    def _client():
        client = holder.get("client")
        if client is None:
            client = UnlimitedSvgClient(
                base_url=base_url,
                model=model,
                model_path=model_path,
                api_key=api_key,
                timeout_s=timeout_s,
                max_tokens=max_tokens,
                output_mode=output_mode,
            )
            holder["client"] = client
        return client

    def runner(context):
        from .p3_l2 import L2Unavailable

        frames = context.get("frames") or ()
        if not frames:
            raise L2Unavailable("l2_no_frame")
        out = _client().extract(frames[-1])
        structure = out.get("structure") or {}
        context["l2_svg_structure"] = structure
        context["l2_scope"] = {
            "backend": "unlimited-svg",
            "output_mode": output_mode,
            "element_count": structure.get("element_count", 0),
            "svg_structure": structure,
        }
        rendered = out.get("rendered")
        if rendered is not None:
            crops = context.setdefault("model_crops", [])
            crops.append({
                "image": rendered,
                "kind": "svg_rendered",
                "label": "Unlimited-SVG 结构辅助图",
            })
        return ()

    runner.capabilities = lambda: UnlimitedSvgClient.capabilities()
    runner.backend_kind = "unlimited-svg"
    return runner


def _build_legacy_l2_runner(l2_cfg, repo_path, checkpoint):
    adapter_holder = {}

    def runner(context):
        from .p3_l2 import run_l2
        adapter = adapter_holder.get("adapter")
        if adapter is None:
            from .win11_l2_backend import RelateAnythingAdapter
            adapter = RelateAnythingAdapter(repo_path, checkpoint)
            adapter_holder["adapter"] = adapter
        frames = context.get("frames") or ()
        if not frames:
            raise RuntimeError("l2_no_frame")
        boxes = context.get("l1_boxes_px") or []
        labels = context.get("l1_labels") or []
        vocabulary = list(l2_cfg.get("vocabulary") or [])
        candidates, _rejected, scope = run_l2(
            adapter, frames[-1], boxes, labels, vocabulary,
            vocabulary_id=str(l2_cfg.get("vocabulary_id") or "default"),
            with_scope=True)
        if isinstance(scope, dict):
            context["l2_scope"] = scope
        return candidates

    runner.backend_kind = "legacy"
    return runner


def _l3_perf_kwargs(l3_cfg):
    return {key: l3_cfg[key] for key in _L3_PERF_KEYS
            if key in l3_cfg and l3_cfg[key] is not None}


def _build_local_backend(l3_cfg):
    model_path = l3_cfg.get("model_path")
    if not model_path:
        return None
    from .l3_availability import local_understanding_availability
    available, reason = local_understanding_availability()
    if not available:
        print("[convergence] 本地理解不可用：" + reason)
        return None
    try:
        from .win11_l3_backend import LocalTransformersL3Backend
    except Exception:  # noqa: BLE001
        return None
    shared = l3_cfg.get("shared_provider")
    if shared is not None:
        return shared
    if str(l3_cfg.get("isolation") or "inproc").lower() == "process":
        try:
            from .win11_l3_process import SubprocessL3Backend
            backend = SubprocessL3Backend(
                model_path=model_path,
                max_new_tokens=l3_cfg.get("max_new_tokens"),
                timeout_s=float(l3_cfg.get("timeout_s") or 180.0),
                infer_timeout_s=float(l3_cfg.get("infer_timeout_s") or 120.0),
                load_timeout_s=float(l3_cfg.get("load_timeout_s") or 60.0),
                **_l3_perf_kwargs(l3_cfg))
            print("[convergence] 本地理解模型在独立子进程中运行")
            return backend
        except Exception as exc:  # noqa: BLE001
            print("[convergence] 子进程隔离后端不可用（%s）；回退进程内"
                  % (type(exc).__name__,))
    if str(l3_cfg.get("channel") or "transformers").lower() == "hf-vlm":
        try:
            from .hf_vlm import build_hf_vision_provider
            provider = build_hf_vision_provider({
                "model_path": model_path,
                "timeout": float(l3_cfg.get("timeout") or 120.0),
                "max_new_tokens": l3_cfg.get("max_new_tokens"),
                "dtype": l3_cfg.get("dtype") or "float32",
            })
            return LocalTransformersL3Backend(
                provider=provider,
                timeout_s=float(l3_cfg.get("timeout_s") or 180.0),
                infer_timeout_s=float(l3_cfg.get("infer_timeout_s") or 120.0),
                load_timeout_s=float(l3_cfg.get("load_timeout_s") or 60.0),
                max_new_tokens=l3_cfg.get("max_new_tokens"))
        except Exception as exc:  # noqa: BLE001
            message = " ".join(str(exc).split())[:200]
            print("[convergence] hf-vlm 通道装配失败（%s）：%s；"
                  "不回退默认装载器，本地理解按不可用处理"
                  % (type(exc).__name__, message or "无异常信息"))
            return None
    try:
        return LocalTransformersL3Backend(
            model_path=model_path,
            max_new_tokens=l3_cfg.get("max_new_tokens"),
            timeout_s=float(l3_cfg.get("timeout_s") or 180.0),
            infer_timeout_s=float(l3_cfg.get("infer_timeout_s") or 120.0),
            load_timeout_s=float(l3_cfg.get("load_timeout_s") or 60.0),
            **_l3_perf_kwargs(l3_cfg))
    except Exception as exc:  # noqa: BLE001
        message = " ".join(str(exc).split())[:200]
        print("[convergence] 本地理解后端不可用（%s）：%s；"
              "装载方式（l3.channel）=%s，计算精度（l3.dtype）=%s"
              % (type(exc).__name__, message or "无异常信息",
                 l3_cfg.get("channel") or "transformers",
                 l3_cfg.get("dtype") or "float32"))
        return None


def _warn_if_low_accuracy_detector(detector):
    name = type(detector).__name__
    if name == "RTMDet":
        print("[convergence] 检测器 RTMDet：人贴画面边缘/身体被裁时可能漏检，"
              "躺倒跪伏也有漏检；不具备跌倒检测能力。")
        return True
    if name == "YoloOnnxDetector":
        print("[convergence] 检测器 YOLO（自备权重）：其许可证由你自行确认，"
              "不随包分发。")
        return True
    return False


def build_runtime(venue, cameras, *, event_db, stop_event=None,
                  merge_gap_s=None, quiesce_s=None, habituation=None,
                  bus=None, baseline_db=None, media_runs=None,
                  async_warmup=False):
    """唯一装配路径：检测、理解模型与通知出口都在这里接线。"""
    ev_cfg = (venue.get("events")
              if isinstance(venue, dict) and isinstance(venue.get("events"), dict)
              else {})
    if merge_gap_s is None and quiesce_s is None:
        raw_mg = ev_cfg.get("merge_gap_s")
        merge_gap_s = float(raw_mg) if raw_mg is not None else 15.0
        raw_qs = ev_cfg.get("quiesce_s")
        quiesce_s = (float(raw_qs) if raw_qs is not None
                     else max(30.0, float(merge_gap_s) + 15.0))
        quiesce_s = max(float(quiesce_s), float(merge_gap_s))
    else:
        if merge_gap_s is None:
            raw_mg = ev_cfg.get("merge_gap_s")
            merge_gap_s = float(raw_mg) if raw_mg is not None else min(15.0, float(quiesce_s))
        if quiesce_s is None:
            raw_qs = ev_cfg.get("quiesce_s")
            quiesce_s = (float(raw_qs) if raw_qs is not None
                         else max(30.0, float(merge_gap_s) + 15.0))
    merge_mode = str(ev_cfg.get("merge_mode") or "auto").strip().lower()
    if merge_mode not in ("auto", "rule", "off"):
        merge_mode = "auto"
    analyzing = bool(media_runs)
    from .convergence_detection import CameraDetection
    from .win11_convergence import ConvergenceRuntime

    def _detection_factory(camera):
        det_cfg = camera.get("detector") or {}
        if det_cfg.get("engine") == "none" or not det_cfg.get("model"):
            return CameraDetection(camera, None)
        from .detector_factory import plan_detector
        plan = plan_detector(
            det_cfg["model"],
            conf=det_cfg.get("conf"),
            classes=det_cfg.get("classes", DEFAULT_PERSON_CLASSES),
            input_size=det_cfg.get("input_size"))
        if not plan.ok:
            print("[convergence] 相机 %s 检测不可用（%s）：%s"
                  % (camera.get("id"), plan.issue or "unknown",
                     plan.detail or ""))
            failed = CameraDetection(camera, None)
            failed.detector_plan = plan
            return failed
        _warn_if_low_accuracy_detector(plan.detector)
        ok = CameraDetection(camera, plan.detector)
        ok.detector_plan = plan
        return ok

    understanding_provider = None
    understanding_model_ref = None
    l3_cfg = venue.get("l3") or {}
    if l3_cfg.get("enabled") is True and l3_cfg.get("provider") == "cloud":
        try:
            from .cloud_l3 import build_cloud_backend
            cloud_backend, reason = build_cloud_backend(l3_cfg)
        except Exception as exc:  # noqa: BLE001
            cloud_backend, reason = None, type(exc).__name__
        if cloud_backend is None:
            print("[convergence] 云端理解未启用：%s；基础事件照常" % (reason,))
        else:
            understanding_provider = cloud_backend
            understanding_model_ref = cloud_backend.model_ref
            print("[convergence] 云端理解已启用：%s" % (
                l3_cfg.get("model") or "?",))
            local_backend = _build_local_backend(l3_cfg)
            if local_backend is not None:
                try:
                    from .l3_fallback import FallbackVisionBackend
                    understanding_provider = FallbackVisionBackend(
                        cloud_backend, local_backend,
                        fail_threshold=int(
                            l3_cfg.get("fallback_after_failures") or 3),
                        cooldown_s=float(
                            l3_cfg.get("fallback_cooldown_s") or 300.0))
                    understanding_model_ref = (
                        "%s|fallback:%s" % (cloud_backend.model_ref,
                                            local_backend.model_ref))
                    print("[convergence] 已挂载本地回退：云端连续失败后自动转本地")
                except Exception as exc:  # noqa: BLE001
                    print("[convergence] 本地回退未挂载（%s）；仅用云端"
                          % (type(exc).__name__,))
    needs_async_warmup = False
    if l3_cfg.get("enabled") is True and l3_cfg.get("provider", "local") == "local":
        ch = str(l3_cfg.get("channel") or "transformers").strip().lower()
        if ch in ("ollama", "local-api"):
            base_url = l3_cfg.get("base_url") or (
                "http://127.0.0.1:11434/v1" if ch == "ollama" else "http://127.0.0.1:8080/v1"
            )
            model_name = l3_cfg.get("model")
            if not model_name:
                print("[convergence] l3.%s 需要显式 model；理解保持关闭" % (ch,))
            else:
                try:
                    from .local_openai_l3 import LocalOpenAIVisionBackend
                    understanding_provider = LocalOpenAIVisionBackend(
                        base_url=base_url,
                        model=model_name,
                        timeout_s=float(l3_cfg.get("timeout_s") or 60.0),
                    )
                    understanding_model_ref = "%s:%s" % (ch, model_name)
                    if async_warmup:
                        needs_async_warmup = True
                    else:
                        result = understanding_provider.warmup()
                        if not result.get("ok"):
                            print("[convergence] 本地引擎探测未就绪（%s）；事件触发时重试"
                                  % (result.get("error"),))
                except Exception as exc:  # noqa: BLE001
                    print("[convergence] 本地引擎后端不可用（%s）；基础事件照常"
                          % (type(exc).__name__,))
                    understanding_provider = None
        else:
            model_path = l3_cfg.get("model_path")
            if not model_path:
                print("[convergence] l3.enabled 需要显式 model_path；理解保持关闭")
            else:
                try:
                    understanding_provider = _build_local_backend(l3_cfg)
                    if understanding_provider is None:
                        raise RuntimeError("local_backend_unavailable")
                    understanding_model_ref = "local:%s" % (model_path,)
                    warm = getattr(understanding_provider, "warmup", None)
                    if callable(warm):
                        if async_warmup:
                            needs_async_warmup = True
                        else:
                            result = warm()
                            if not result.get("ok"):
                                print("[convergence] 模型预热失败（%s）；首个事件会承担加载开销"
                                      % (result.get("error"),))
                except Exception as exc:  # noqa: BLE001
                    print("[convergence] 本地理解模型不可用（%s）；基础事件照常"
                          % (type(exc).__name__,))
                    understanding_provider = None

    data_dir = os.path.dirname(os.path.abspath(str(event_db))) if event_db else None
    runtime_cls = _conv_attr("ConvergenceRuntime", ConvergenceRuntime)
    build_policy_fn = _conv_attr("_build_policy_config", _build_policy_config)
    build_rec_hook = _conv_attr("_build_recording_hook", _build_recording_hook)
    build_recs = _conv_attr("_build_recorders", _build_recorders)
    build_enh = _conv_attr("_build_enhancement", _build_enhancement)
    ev_ret = _conv_attr("_event_retention", _event_retention)
    runtime_kwargs = {
        "merge_gap_s": merge_gap_s, "quiesce_s": quiesce_s,
        "detection_factory": _detection_factory,
        "understanding_provider": understanding_provider,
        "understanding_model_ref": understanding_model_ref,
        "onset_frame_limit": int(l3_cfg.get("onset_frames") or 3),
        "narrative_enabled": l3_cfg.get("narrative") is True,
        "structured_prompt": l3_cfg.get("structured") is not False,
        "policy": build_policy_fn(l3_cfg, venue, event_db=event_db),
        "incremental_cfg": (l3_cfg.get("incremental")
                            if isinstance(l3_cfg.get("incremental"), dict) else None),
        "retention_cfg": (venue.get("material_retention")
                          if isinstance(venue.get("material_retention"), dict)
                          else None),
        "recording_hook": (None if analyzing
                           else build_rec_hook(venue, cameras, data_dir=data_dir)),
        "habituation": habituation,
        "bus": bus,
        "recorders": [] if analyzing else build_recs(venue, cameras, data_dir=data_dir),
        "event_retention": {} if analyzing else ev_ret(venue, cameras),
        "enhancement": build_enh(venue),
        "notify_cfg": None if analyzing else (venue.get("notify") or None),
        "media_runs": media_runs,
    }
    import inspect
    try:
        if "merge_mode" in inspect.signature(runtime_cls).parameters:
            runtime_kwargs["merge_mode"] = merge_mode
    except (TypeError, ValueError):
        pass
    runtime = runtime_cls(cameras, event_db=event_db, stop_event=stop_event,
                          **runtime_kwargs)
    runtime.baseline_db_path = baseline_db
    runtime.understanding_provider = understanding_provider
    # 运动判官复用同一个理解客户端：帧差判据含糊时问它"这值得记一笔吗"。
    # 只借用已有客户端，不额外建连接；理解关闭时它是 None，判官自动放行。
    runtime.verdict_client = understanding_provider
    l1_budget = _build_l1_budget(l3_cfg)
    if l1_budget is not None and hasattr(runtime, "understanding"):
        runtime.understanding.l1_budget = l1_budget
    if needs_async_warmup and hasattr(runtime, "understanding"):
        runtime.understanding._needs_warmup = True
    return runtime


def _build_l1_budget(l3_cfg):
    """按 l3.compaction 配置构建覆盖保证 L1Budget；未启用返回 None（沿用默认）。"""
    comp = (l3_cfg or {}).get("compaction")
    if not isinstance(comp, dict) or comp.get("enabled") is not True:
        return None
    from .slow_path import L1Budget

    max_frames = int((l3_cfg or {}).get("onset_frames") or 3)
    comp_cfg = {
        k: v for k, v in comp.items()
        if k in ("cell_size", "ssim_threshold", "pixel_diff_threshold",
                 "min_changed_pixels", "enable_staggered")
    }
    kwargs = {
        "max_frames": max_frames,
        "coverage_compaction": True,
        "compaction_cfg": comp_cfg,
    }
    if comp.get("max_change_crops") is not None:
        kwargs["max_change_crops"] = int(comp["max_change_crops"])
    if comp.get("degrade_crop_side") is not None:
        kwargs["degrade_crop_side"] = int(comp["degrade_crop_side"])
    return L1Budget(**kwargs)


def _local_environment_provider(venue, understanding_provider):
    """把本地理解模型包装成环境识别通道，模型不可用返回 None。"""
    if understanding_provider is None:
        return None
    try:
        from .environment_local import LocalProseEnvironment
        return LocalProseEnvironment(understanding_provider)
    except Exception:  # noqa: BLE001
        return None


def _auto_establish_baselines(server, runtime, cameras, *,
                              wait_s=20.0, timeout_s=60.0):
    """后台线程为缺少环境基线的相机自动建立一次。"""
    if getattr(runtime, "understanding_provider", None) is None:
        return
    db_path = getattr(runtime, "baseline_db_path", None)
    if not db_path:
        return

    def _worker():
        from .db import connect as _connect, environment_baseline_status, init_schema
        try:
            bootstrap = _connect(db_path)
            try:
                init_schema(bootstrap)
            finally:
                bootstrap.close()
        except Exception as exc:  # noqa: BLE001
            print("[convergence] 环境基线库不可用（%s）；环境基线保持未建立"
                  % (type(exc).__name__,))
            return
        for camera in cameras:
            camera_id = camera.get("id")
            if not camera_id:
                continue
            try:
                conn = _connect(db_path)
                try:
                    status = environment_baseline_status(conn, camera_id)
                finally:
                    conn.close()
            except Exception:  # noqa: BLE001
                continue
            if status.get("state") == "ready":
                continue
            deadline = time.time() + wait_s
            while time.time() < deadline:
                try:
                    if getattr(server, "monitors", {}).get(camera_id) is not None:
                        break
                except Exception:  # noqa: BLE001
                    break
                time.sleep(0.5)
            target = server
            if not callable(getattr(target, "establish_environment_baseline", None)):
                target = getattr(server, "state", None)
            establish = getattr(target, "establish_environment_baseline", None)
            if not callable(establish):
                print("[convergence] %s 环境基线无法自动建立（工作台未提供建立入口）"
                      % (camera_id,))
                continue
            try:
                state, _payload = establish(camera_id)
            except Exception as exc:  # noqa: BLE001
                print("[convergence] %s 环境基线建立失败（%s）"
                      % (camera_id, type(exc).__name__))
                continue
            if state == "ok":
                print("[convergence] %s 环境基线已建立" % (camera_id,))
            else:
                print("[convergence] %s 环境基线未建立（%s）"
                      % (camera_id, state))

    thread = threading.Thread(target=_worker, name="baseline-bootstrap",
                              daemon=True)
    thread.start()


def _merge_saved_zones(cameras, primary_db, *, legacy_db=None):
    """把工作台保存的圈选并进相机配置。"""
    from .zones import resolve_zone_set
    for camera in cameras:
        camera_id = camera.get("id")
        if not camera_id:
            continue
        zones, source = resolve_zone_set(
            camera_id, [primary_db, legacy_db], camera.get("zones") or [])
        if source == "none":
            continue
        camera["zones"] = zones
