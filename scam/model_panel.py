"""model_panel.py —— 工作台里的“换模型”面板：清单、下载、验证。

为什么要一个模块而不是在 server.py 里写几十行：换模型的三个动作（看有哪些、
下载、真跑验证）都要和 CLI 完全一致。两边各写一遍必然漂移——本项目已经
因为“配置界面能选、后端不认”反复踩坑。这里让界面和 CLI 共用同一组函数。

纪律：面板只展示可核实的事实（是否安装、体积、缺哪个依赖、许可），
不显示“预计精度”“推荐指数”这类没有实测支撑的数字。
"""

from __future__ import annotations

import os

from . import model_jobs, model_registry
from .win11_launcher import resolve_detector_model_path


def _selected_name(venue):
    """当前配置指向哪个已注册模型（按 model_path 反查）；认不出返回 None。"""
    l3 = (venue or {}).get("l3") or {}
    path = l3.get("model_path")
    if not path:
        return None
    normalized = str(path).replace("\\", "/").rstrip("/")
    for name in model_registry.catalog():
        try:
            target = str(model_registry.install_dir(name)).replace("\\", "/").rstrip("/")
        except model_registry.UnknownModel:
            continue
        if normalized != target:
            continue
        # 只有理解模型才算“当前在用”：检测模型写进 model_path 是配置错误，
        # 不能显示成正常选中。
        if model_registry.entry(name).get("kind") != "vlm":
            return None
        return name
    return None


def _config_problem(venue, selected):
    """配置指向了不能当理解后端的模型时，明确说出来。

    这种配置多半来自手改文件或旧版本界面：值守会起不来，而面板如果只是
    不显示“当前在用”，用户看不出哪里错了。
    """
    l3 = (venue or {}).get("l3") or {}
    path = l3.get("model_path")
    if not path or selected is not None:
        return None
    for name in model_registry.catalog():
        try:
            target = str(model_registry.install_dir(name))
        except model_registry.UnknownModel:
            continue
        if str(path).replace("\\", "/").rstrip("/") == \
                target.replace("\\", "/").rstrip("/"):
            item = model_registry.entry(name)
            if item.get("kind") != "vlm":
                return ("理解配置指向了%s模型（%s），它不是看图说话模型；"
                        "值守会因此起不来。请改选理解模型。"
                        % (item.get("kind"), name))
    return None


def catalog_view(venue=None, *, with_jobs=True):
    """面板数据：每个模型的真实安装状态 + 当前选中的是哪个。"""
    selected = _selected_name(venue)
    problem = _config_problem(venue, selected)
    items = []
    for name in sorted(model_registry.catalog()):
        item = model_registry.entry(name)
        # 检测模型是内置基础能力，不对用户暴露：用户看到"变化检测 /
        # rtmdet-n-person"这种条目只会困惑（既不能换、也不是他要管的事），
        # 还容易误以为选错就会出问题。列表里直接不出现。
        if item.get("kind") == "detector":
            continue
        installed = model_registry.is_installed(name)
        entry = {
            "name": name,
            "kind": item.get("kind"),
            "purpose": item.get("kind"),
            "location": "local",
            "title": item.get("title"),
            "installed": installed,
            "size_mb": (model_registry.installed_size_mb(name)
                         if installed else 0),
            "approx_size_mb": item.get("approx_size_mb"),
            "license": item.get("license"),
            "note": item.get("note"),
            "bundled": bool(item.get("bundled")),
            "missing_requirements": model_registry.missing_requirements(name),
            "selected": name == selected,
        }
        if with_jobs:
            job = model_jobs.latest(name)
            entry["job"] = job
        items.append(entry)
    # 本机登记的模型与发布清单合并展示（来源标记不同）
    from . import local_model_registry as local_registry
    for name, local in (local_registry.as_catalog_entries(
            model_registry.models_root()).items()):
        if any(m.get("name") == name for m in items):
            continue
        items.append({
            "name": name,
            "kind": "vlm",
            "purpose": "vlm",
            "location": "local",
            "title": local.get("title"),
            "installed": local.get("installed"),
            "size_mb": 0,
            "approx_size_mb": None,
            "license": None,
            "note": local.get("note"),
            "bundled": False,
            "missing_requirements": [],
            "selected": False,
            "job": None,
            "model_path": local.get("model_path"),
            "source": "local",
            "model_type": local.get("model_type"),
        })
    l3 = (venue or {}).get("l3") or {}
    selected = _selected_name(venue)
    for cam in (venue or {}).get("cameras") or []:
        if not isinstance(cam, dict) or cam.get("enabled", True) is False:
            continue
        det = cam.get("detector")
        if not isinstance(det, dict) or det.get("engine") != "onnx":
            continue
        det_model = resolve_detector_model_path(str(det.get("model") or "").strip())
        if not det_model or not os.path.isfile(det_model):
            continue
        base_name = os.path.basename(det_model)
        try:
            size_mb = max(1, int(round(os.path.getsize(det_model) / (1024 * 1024))))
        except OSError:
            size_mb = 0
        matched = False
        for item in items:
            if item.get("kind") != "detector":
                continue
            item_name = str(item.get("name") or "")
            if base_name.lower() in (item_name.lower(), item_name.lower() + ".onnx"):
                item["installed"] = True
                item["selected"] = True
                if not item.get("size_mb") and size_mb:
                    item["size_mb"] = size_mb
                matched = True
                break
        if not matched and not any(m.get("name") == base_name for m in items):
            items.append({
                "name": base_name,
                "kind": "detector",
                "purpose": "detector",
                "location": "local",
                "title": "本机目标检测模型",
                "installed": True,
                "size_mb": size_mb,
                "approx_size_mb": None,
                "license": None,
                "note": None,
                "bundled": False,
                "missing_requirements": [],
                "selected": True,
                "job": None,
                "source": "configured",
            })

    if (l3.get("enabled") is True and l3.get("provider") == "local"
            and str(l3.get("channel") or "").lower() in ("ollama", "local-api")
            and isinstance(l3.get("model"), str) and l3.get("model").strip()):
        eng_model = l3["model"].strip()
        if not any(m.get("name") == eng_model for m in items):
            items.append({
                "name": eng_model,
                "kind": "vlm",
                "purpose": "vlm",
                "location": "local",
                "title": "本机极速引擎模型",
                "installed": True,
                "size_mb": 0,
                "approx_size_mb": None,
                "license": None,
                "note": None,
                "bundled": False,
                "missing_requirements": [],
                "selected": True,
                "job": None,
                "source": "local-engine",
            })
        selected = eng_model

    l2_cfg = (venue or {}).get("l2") or {}
    if isinstance(l2_cfg, dict) and l2_cfg.get("enabled") is True:
        l2_name = str(l2_cfg.get("model") or "baidu/Unlimited-SVG").strip()
        if l2_name and not any(m.get("name") == l2_name for m in items):
            items.append({
                "name": l2_name,
                "kind": "relation",
                "purpose": "relation",
                "location": "local",
                "title": "视觉结构增强模型",
                "installed": True,
                "size_mb": 0,
                "approx_size_mb": None,
                "license": None,
                "note": None,
                "bundled": False,
                "missing_requirements": [],
                "selected": True,
                "job": None,
                "source": "configured",
            })

    cloud = _cloud_entry(l3)
    if cloud is not None:
        items.append(cloud)
        if l3.get("provider") == "cloud":
            selected = cloud["name"]
    return {
        "schema": "scam.models/v1",
        "root": str(model_registry.models_root()),
        "models": items,
        "selected": selected,
        "config_problem": problem,
        "enabled": l3.get("enabled") is True,
        "provider": l3.get("provider") or "local",
        "running": model_jobs.running(),
        # 本机已下载但不在清单里的模型：让"下好了却看不见"这件事不再发生。
        # 只读扫描，失败不影响清单本身（面板不能因为扫描异常而空白）。
        "local_scanned": _scanned_local_models(),
    }


def _scanned_local_models():
    """扫描本机可用但未登记的模型（只报告，不自动登记）。

    为什么不自动登记：登记意味着写入配置与磁盘布局约定；扫描只回答
    "本机有什么"。选择哪个由用户在界面上显式确认。
    """
    try:
        from .local_models import scan_local_models
        report = scan_local_models()
    except Exception:  # noqa: BLE001 - 扫描失败不得让面板整体不可用
        return {"models": [], "skipped": [], "roots": [],
                "error": "scan_failed"}
    listed = {str(model_registry.install_dir(n)) for n in model_registry.catalog()
              if _safe_install_dir(n)}
    from . import local_model_registry as local_registry
    registered = local_registry.load(model_registry.models_root())
    known_paths = {str(v.get("path") or "") for v in registered.values()}
    listed |= known_paths   # 已登记的也不再当"未采用"列出
    fresh = []
    for item in report.get("models") or []:
        path = str(item.get("path") or "")
        if path in listed:
            continue   # 已在清单或登记簿里的不重复列
        fresh.append(item)
    return {
        "models": fresh,
        "skipped": report.get("skipped") or [],
        "roots": report.get("roots") or [],
    }


def adopt_local(name, path, note=None):
    """把一个本机模型登记为可选模型（工作台"采用"按钮的后端）。

    只登记不搬文件：模型留在用户原来的位置。失败抛 ValueError 并说明原因，
    由界面如实展示（例如"不是可用模型目录"）。
    """
    from . import local_model_registry as local_registry
    return local_registry.register(model_registry.models_root(), name, path,
                                   note=note)


def drop_local(name):
    """从登记簿移除（不删模型文件）。返回被移除条目或 None。"""
    from . import local_model_registry as local_registry
    return local_registry.unregister(model_registry.models_root(), name)


def _safe_install_dir(name):
    try:
        return model_registry.install_dir(name)
    except Exception:  # noqa: BLE001
        return None


def _cloud_entry(l3):
    """当前云端理解模型也要出现在模型表里（不能只列本机模型）。

    只列**正在使用**的云端模型；没开云端/没配模型时返回 None，不造一行
    "未选择"的假数据。
    """
    if l3.get("enabled") is not True or l3.get("provider") != "cloud":
        return None
    model = l3.get("model")
    if not isinstance(model, str) or not model.strip():
        return None
    configured = bool(l3.get("base_url")) and bool(
        l3.get("key_env") or l3.get("api_key_ref")) and bool(
        l3.get("image_upload_consent"))
    return {
        "name": model.strip(),
        "kind": "vlm",
        "purpose": "vlm",
        "location": "cloud",
        "title": "云端理解模型",
        "installed": configured,
        "size_mb": 0,
        "approx_size_mb": None,
        "license": None,
        "note": None,
        "bundled": False,
        "missing_requirements": [] if configured else ["云端地址或密钥未配置"],
        "selected": True,
        "job": None,
    }


def pull(name, *, revision=None):
    """后台下载模型。返回任务快照；参数非法抛 ValueError/UnknownModel。"""
    model_registry.entry(name)  # 先校验名字，未知模型直接拒绝，不建任务

    def _run(log):
        from . import model_fetch
        log("开始下载 %s" % (name,))
        result = model_fetch.pull(name, revision=revision)
        if result.get("skipped") == "already":
            log("已安装，跳过下载")
        elif result.get("skipped") == "bundled":
            log("内置模型，无需下载")
        else:
            log("下载完成 %.1f MB" % (result.get("size_mb") or 0,))
        return result

    return model_jobs.start("pull", name, _run, step="下载")


def verify(name):
    """后台真跑一次推理。没安装就直接报错，不建一个必然失败的任务。"""
    item = model_registry.entry(name)
    # 只有理解模型能走“真跑一次看图说话”。检测模型拿同一个探针图去问会被
    # 当成 VLM 加载，报一句没头没尾的加载失败——用户以为模型坏了。
    if item.get("kind") != "vlm":
        raise ValueError(
            "只能验证理解模型（看图说话）；%s 的类型是 %s"
            % (name, item.get("kind")))
    if not model_registry.is_installed(name):
        raise ValueError("模型尚未安装：%s" % (name,))

    def _run(log):
        from . import model_doctor
        log("加载并推理一次…")
        report = model_doctor.verify_registered(name)
        log("首次调用（含加载）%.1f 秒" % (report["first_call_seconds"],))
        log("后续调用 %.1f 秒" % (report["infer_seconds"],))
        log("模型回答：%s" % (report.get("reply"),))
        return report

    return model_jobs.start("verify", name, _run, step="验证")


def job_status(job_id):
    """任务快照；不存在返回 None。"""
    return model_jobs.snapshot(job_id)
