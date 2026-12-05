"""capabilities.py —— 系统能力清单：现在这套部署到底能做什么、不能做什么、为什么。

这个模块存在的理由（本项目反复出现的真实问题）：能力"存在但没接线"、
"配置了却静默不工作"、"依赖缺失但界面正常"。用户无从判断，运维只能猜。

所以这里**只报可核实的结论**，每一项都是三选一：

- available    —— 当前配置下确实能用；
- requires     —— 能用，但需要先做某件事（给出具体做法）；
- unavailable  —— 当前做不了，并给出**为什么**。

绝不出现"可能可用""大概支持"这种含糊状态。
"""

from __future__ import annotations

import os
import shutil

ENTITY = "scam.capabilities/v1"

AVAILABLE = "available"
REQUIRES = "requires"
UNAVAILABLE = "unavailable"


def _item(ident, title, status, reason=None, how=None):
    return {"id": ident, "title": title, "status": status,
            "reason": reason, "how": how}


def probe(db_path=None, venue=None, access=None):
    """探测当前部署的能力。只读：不加载模型、不触网、不改数据。"""
    venue = venue or {}
    items = []
    cameras = [cam for cam in (venue.get("cameras") or [])
               if isinstance(cam, dict) and cam.get("enabled", True)]
    l3 = venue.get("l3") or {}

    items.append(_camera_item(cameras))
    items.append(_detector_item(cameras))
    items.append(_understanding_item(l3))
    items.append(_environment_item(l3))
    items.append(_narrative_item(l3))
    items.extend(_db_items(db_path))
    items.append(_recording_item(venue))
    items.append(_access_item(access or venue.get("access") or {}))
    items.extend(_guard_items())
    return {"schema": ENTITY, "items": items,
            "summary": _summary(items)}


def _camera_item(cameras):
    if not cameras:
        return _item("camera", "接入摄像头", REQUIRES,
                     reason="还没有启用任何摄像头",
                     how="在首次设置向导里添加摄像头，或在场所档案里填写来源")
    return _item("camera", "接入摄像头", AVAILABLE,
                 reason="已配置 %d 路" % len(cameras))


def _detector_item(cameras):
    configured = [cam for cam in cameras
                  if (cam.get("detector") or {}).get("model")]
    if not configured:
        return _item("detector", "目标检测（画框）", REQUIRES,
                     reason="还没有为本机配置目标检测模型，系统只记录画面变化、不产生目标框",
                     how="在设备设置里选择一个本机检测模型（精度不足时保持“仅预览”）")
    return _item("detector", "目标检测（画框）", AVAILABLE,
                 reason="%d 路已配置检测模型" % len(configured))


def _understanding_item(l3):
    if not l3.get("enabled"):
        return _item("understanding", "画面理解（生成描述）", REQUIRES,
                     reason="理解未启用",
                     how="在理解配置中启用，并选择云端或本地模型")
    provider = l3.get("provider", "local")
    if provider == "cloud":
        ready = bool(l3.get("base_url")) and bool(
            l3.get("key_env") or l3.get("api_key_env")
            or l3.get("api_key_ref"))
        if ready and l3.get("image_upload_consent") is True:
            return _item("understanding", "画面理解（生成描述）", AVAILABLE,
                         reason="云端通道已配置")
        return _item("understanding", "画面理解（生成描述）", REQUIRES,
                     reason="云端服务缺少地址或密钥，或还没有同意上传画面",
                     how="在画面理解设置里补齐服务地址与密钥，并确认允许上传画面")
    try:
        from .l3_availability import local_understanding_availability
        available, reason = local_understanding_availability()
    except Exception:  # noqa: BLE001
        available, reason = False, "probe_failed"
    if available:
        return _item("understanding", "画面理解（生成描述）", AVAILABLE,
                     reason="本地模型运行环境就绪")
    return _item("understanding", "画面理解（生成描述）", UNAVAILABLE,
                 reason="本地理解环境不可用：%s" % (reason,),
                 how="改配云端通道，或安装本地模型运行环境")


def _environment_item(l3):
    """环境识别走哪条路：复用理解后端，还是仍需单独的 Ollama。"""
    if (l3 or {}).get("enabled"):
        provider = (l3 or {}).get("provider", "local")
        return _item("environment", "环境识别（管理员点选）", AVAILABLE,
                     reason="复用%s理解后端，只配一次模型" % (
                         "云端" if provider == "cloud" else "本地"))
    return _item("environment", "环境识别（管理员点选）", REQUIRES,
                 reason="未启用理解，环境识别仍走本机 Ollama 服务",
                 how="启用理解后自动复用同一后端；或在本机 11434 提供 qwen3-vl")


def _narrative_item(l3):
    if l3.get("narrative") is True and l3.get("enabled"):
        return _item("narrative", "事件叙事（为什么/可能走向）", AVAILABLE,
                     reason="已开启；仅在理解队列空闲时运行")
    return _item("narrative", "事件叙事（为什么/可能走向）", REQUIRES,
                 reason="叙事默认关闭（每次多一次模型调用，属成本取舍）",
                 how="在画面理解设置里开启事件叙事")


def _db_items(db_path):
    items = []
    has_db = bool(db_path) and os.path.isfile(str(db_path))
    for ident, title in (
            ("search", "按描述检索事件"),
            ("report", "主动报告"),
            ("metrics", "分层度量"),
            ("baseline", "场所基线")):
        if has_db:
            items.append(_item(ident, title, AVAILABLE, reason="事件库可用"))
        else:
            items.append(_item(ident, title, UNAVAILABLE,
                               reason="未接线事件库或库文件不存在",
                               how="在工作台中指定事件库路径"))
    if has_db:
        try:
            from .attention_baseline import profile
            learned = profile(str(db_path))
            days = int(learned.get("samples_days") or 0)
        except Exception:  # noqa: BLE001
            days = 0
        if days >= 3:
            items.append(_item("baseline_ready", "基线可用于排序", AVAILABLE,
                               reason="已积累 %d 天历史" % days))
        else:
            items.append(_item("baseline_ready", "基线可用于排序", REQUIRES,
                               reason="历史不足 3 天，基线判为“无法判断”",
                               how="继续运行积累历史"))
        try:
            from .recompute import plan as recompute_plan
            planned = recompute_plan(str(db_path), limit=1)
            count = (planned.get("counts") or {}).get("candidates") or 0
        except Exception:  # noqa: BLE001
            count = 0
        if count:
            items.append(_item("recompute", "历史证据重算", AVAILABLE,
                               reason="存在可重算的候选事件"))
        else:
            items.append(_item("recompute", "历史证据重算", REQUIRES,
                               reason="暂无可重算候选（需要事件描述 + 证据帧）",
                               how="积累事件后再试"))
    return items


def _recording_item(venue):
    ffmpeg = shutil.which("ffmpeg")
    record_enabled = bool((venue.get("recording") or {}).get("enabled")) \
        or bool(venue.get("record_enabled")) or any(
        (cam.get("record_enabled") for cam in (venue.get("cameras") or [])
         if isinstance(cam, dict)))
    if not ffmpeg:
        return _item("recording", "事件录像与回放", UNAVAILABLE,
                     reason="本机未找到 ffmpeg（不随包分发）",
                     how="安装 ffmpeg 并加入 PATH")
    if not record_enabled:
        return _item("recording", "事件录像与回放", REQUIRES,
                     reason="已找到 ffmpeg，但录像未启用",
                     how="在配置中开启录像")
    return _item("recording", "事件录像与回放", AVAILABLE,
                 reason="ffmpeg 就绪且录像已启用")


def _access_item(access_cfg):
    if (access_cfg or {}).get("enabled"):
        return _item("access", "分级授权", AVAILABLE,
                     reason="已启用角色与令牌")
    return _item("access", "分级授权", REQUIRES,
                 reason="未启用：当前按本机管理员处理（单用户场景）",
                 how="在访问控制设置里启用并配置令牌")


def _guard_items():
    """尚未实现的能力，必须如实列出，不能让人以为已经有了。"""
    return [
        _item("reid", "跨相机人物关联（同一个人）", UNAVAILABLE,
              reason=("事件里没有目标框，也没有人体裁图；"
                      "没有框的外观特征会被背景淹没，串出来的“同一个人”是猜的"),
              how="需要可信的人物检测与人体特征模型，且许可允许随包"),
        _item("desensitize", "上传前人脸脱敏", UNAVAILABLE,
              reason="按产品判断推迟：不提升可用性，且漏检会造成虚假安全感",
              how="将来作为默认关闭的开关，仅在云端外发前生效"),
        _item("remote", "远程访问", UNAVAILABLE,
              reason="工作台只监听 127.0.0.1，且告警流与配置无鉴权",
              how="通过 SSH 隧道或带鉴权的反向代理访问"),
    ]


def _summary(items):
    counts = {AVAILABLE: 0, REQUIRES: 0, UNAVAILABLE: 0}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return counts


def render_text(report):
    labels = {AVAILABLE: "可用", REQUIRES: "需配置", UNAVAILABLE: "不可用"}
    lines = ["能力清单（%d 项：可用 %s / 需配置 %s / 不可用 %s）" % (
        len(report["items"]),
        report["summary"].get(AVAILABLE),
        report["summary"].get(REQUIRES),
        report["summary"].get(UNAVAILABLE))]
    for item in report["items"]:
        lines.append("")
        lines.append("[%s] %s" % (labels[item["status"]], item["title"]))
        if item.get("reason"):
            lines.append("  原因：%s" % item["reason"])
        if item.get("how"):
            lines.append("  怎么做：%s" % item["how"])
    return "\n".join(lines)
