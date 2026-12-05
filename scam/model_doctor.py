"""model_doctor.py —— 换模型前后的体检：真跑一次，不靠猜。

为什么需要：换模型最容易出的不是"模型差"，而是"根本没加载成功却以为成功"。
常见死法：目录填错、缺 tokenizer、内存不够、端点不通、密钥没配。
每一个都能在值守启动前查出来，不必等相机跑起来才发现。
"""

from __future__ import annotations

import base64
import os
import time


class DoctorError(RuntimeError):
    """体检失败：消息要指向可执行的下一步。"""


def _probe_image(size=(320, 240)):
    """生成一张可辨识的测试图（含色块），不依赖任何外部素材。"""
    import numpy as np

    width, height = size
    image = np.zeros((height, width, 3), dtype=np.uint8)
    image[:, :] = (40, 44, 52)
    image[60:180, 40:140] = (60, 160, 220)
    image[100:210, 180:290] = (90, 200, 120)
    return image


def _encode(image):
    import cv2

    ok, buffer = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    if not ok:
        raise DoctorError("测试图编码失败")
    return base64.b64encode(buffer.tobytes()).decode("ascii")


#: 体检用的短提示：只要模型能读图并回答，就说明装配成功。
PROMPT = "画面里有几个明显的色块？用很短的一句话回答，不要解释。"


def _reply_text(reply):
    """把提供方返回的各种形状压成一句话；判不出内容时抛 DoctorError。

    注意：本地实现返回的是 dict（{"text": ...}）或 None，
    直接 str() 会把 None 变成字符串 "None" 从而假通过——必须显式判空。
    """
    if reply is None:
        raise DoctorError("推理返回 None：加载或推理失败（该接口会吞异常）")
    if isinstance(reply, dict):
        for key in ("text", "description", "answer", "content"):
            value = reply.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        raise DoctorError("推理返回的字典里没有可用文本：%s"
                          % (", ".join(sorted(str(k) for k in reply)) or "空",))
    if isinstance(reply, str):
        if not reply.strip():
            raise DoctorError("推理返回空文本")
        return reply.strip()
    raise DoctorError("无法识别的返回类型：%s" % (type(reply).__name__,))


def _run_once(provider, frame, *, label):
    """跑一次推理并计时。优先用会抛异常的接口，避免失败被静默吞掉。"""
    started = time.time()
    try:
        runner = getattr(provider, "understand_frames", None)
        if callable(runner):
            reply = runner(PROMPT, [frame])
        else:
            reply = provider.understand(PROMPT, [frame])
    except Exception as exc:  # noqa: BLE001 - 上游异常类型不稳定
        raise DoctorError("%s失败：%s" % (label, str(exc)[:300])) from exc
    seconds = round(time.time() - started, 2)
    return seconds, _reply_text(reply)


def verify_local_model(model_path, *, timeout=180, max_new_tokens=24):
    """加载本地 VLM 并跑一次真实推理。返回报告字典；失败抛 DoctorError。"""
    from .models import build_local_transformers

    if not model_path:
        raise DoctorError("没有给出模型目录")
    if not os.path.isdir(str(model_path)):
        raise DoctorError(
            "模型目录不存在：%s（先执行 model pull，或用 --model-path 指定）"
            % (model_path,))
    # 构造是惰性的（真正加载发生在第一次推理），因此加载耗时只能从
    # 首次调用里看，单独计时会得到 0.0 秒这种假数字。
    try:
        provider = build_local_transformers(
            str(model_path), timeout=timeout, max_new_tokens=max_new_tokens)
    except Exception as exc:  # noqa: BLE001 - 上游异常类型不稳定
        raise DoctorError("构造失败：%s" % (str(exc)[:300],)) from exc

    frame = _encode(_probe_image())
    first_seconds, text = _run_once(provider, frame, label="首次调用（含加载）")
    second_seconds, second_text = _run_once(provider, frame, label="后续调用")
    return {"ok": True, "model_path": str(model_path),
            "first_call_seconds": first_seconds,
            "infer_seconds": second_seconds,
            "reply": text[:200],
            "reply_second": second_text[:200]}


def verify_cloud_endpoint(base_url, model_name, *, api_key=None,
                          api_key_ref=None, timeout=45):
    """对云端端点做一次最小调用。返回报告字典；失败抛 DoctorError。"""
    from .models import CloudProviderError, build_provider

    if not base_url:
        raise DoctorError("没有给出云 API 前缀（base_url）")
    if not model_name:
        raise DoctorError("没有给出云模型名（model）")
    key = api_key
    if not key and api_key_ref:
        try:
            from .secrets import get_secret

            key = get_secret(api_key_ref)
        except Exception:  # noqa: BLE001
            key = None
    if not key:
        raise DoctorError("没有可用密钥：请填 api_key，或先保存密钥")
    provider = build_provider({"channel": "cloud", "base": base_url,
                               "model": model_name, "api_key": key,
                               "timeout": timeout})
    if provider is None:
        raise DoctorError("无法构造云端提供方（检查 base_url 是否为 http/https）")
    started = time.time()
    try:
        reply = provider.understand("只回答两个字：可以", [])
    except CloudProviderError as exc:
        raise DoctorError("云端调用失败：%s" % (str(exc)[:300],)) from exc
    except Exception as exc:  # noqa: BLE001
        raise DoctorError("云端调用异常：%s" % (str(exc)[:300],)) from exc
    seconds = round(time.time() - started, 2)
    text = reply if isinstance(reply, str) else str(reply)
    if not text.strip():
        raise DoctorError("云端返回空文本")
    return {"ok": True, "base_url": base_url, "model": model_name,
            "seconds": seconds, "reply": text.strip()[:120]}


def diagnose(l3):
    """按当前配置做体检，返回 (报告, 问题列表)。问题列表为空表示可用。"""
    from . import model_registry

    l3 = l3 if isinstance(l3, dict) else {}
    problems = []
    report = {"provider": l3.get("provider") or "local",
              "enabled": l3.get("enabled") is True}
    if l3.get("enabled") is not True:
        problems.append("理解未启用：事件仍会记录，但不会生成描述")

    provider = report["provider"]
    if provider == "cloud":
        report["base_url"] = l3.get("base_url")
        report["model"] = l3.get("model")
        if not l3.get("base_url"):
            problems.append("未填写云 API 前缀")
        if not l3.get("model"):
            problems.append("未填写云模型名")
        if not (l3.get("api_key_ref") or l3.get("key_env")):
            problems.append("未保存云密钥")
        return report, problems

    path = l3.get("model_path")
    report["model_path"] = path
    if not path:
        catalog = model_registry.catalog()
        suggestion = None
        for name in sorted(catalog):
            if catalog[name].get("kind") != "vlm":
                continue
            if model_registry.is_installed(name):
                suggestion = name
                break
        if suggestion:
            report["suggest_model_path"] = str(
                model_registry.install_dir(suggestion))
            problems.append("未配置本地模型目录；本机已装 %s 可直接使用"
                            % (suggestion,))
        else:
            problems.append("未配置本地模型目录，且本机没有已安装的理解模型")
        return report, problems
    if not os.path.isdir(str(path)):
        problems.append("本地模型目录不存在：%s" % (path,))
    return report, problems


def verify_registered(name, **kwargs):
    """按注册表名字体检：必须是理解模型，且已安装。"""
    from . import model_registry

    item = model_registry.entry(name)
    if item.get("kind") != "vlm":
        raise DoctorError("模型 %s 不是理解模型（种类 %s），不做推理体检"
                          % (name, item.get("kind")))
    if not model_registry.is_installed(name):
        raise DoctorError("模型 %s 尚未安装：先执行 model pull %s" % (name, name))
    return verify_local_model(str(model_registry.install_dir(name)), **kwargs)
