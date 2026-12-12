"""通用 transformers VLM Provider：不绑定任何模型族。

存在的理由
----------
``LocalTransformers`` 把 InternVL 的加载契约、448 固定输入与
``<IMG_CONTEXT>`` 多图协议写进了类本身。那套协议是 InternVL 独有的，换一个
transformers 模型（Qwen-VL、MiniCPM-V 等）就跑不起来，而它们的语义其实完全
一样：**一串有序图像 + 一段提示 → 一段文本**。

本模块用 Hugging Face 的标准接口实现这层语义：
``AutoProcessor`` 做图像预处理与占位符渲染，``model.generate()`` 做生成。
标准接口的好处是**新模型通常不需要改这里的代码**——processor 自己知道该
怎么把图切成 token、该用哪个占位符。

与 LocalTransformers 的关系：**并列，不替换**。后者保留给 InternVL（既有
配置行为逐字节不变），本模块只在显式选择 ``channel="hf-vlm"`` 时使用。

钉住的契约（L3 适配层依赖）
--------------------------
``name = "hf-vlm"``
``_ensure_loaded()``      装配模型；失败上抛（调用方分类为 model_unavailable）
``understand_frames(prompt, frames_b64, frames_meta=None)``  有序多帧，返回
                          dict 或 ``{"text": ...}``；失败上抛
``understand(...)``      同上但失败返回 None（与既有 provider 对齐）
``model_id``             末端短码（用量/日志口径）
``_model``               装配后非 None（``loaded`` 状态据此判定）
``last_usage()``         本地推理用量**未知**（None），绝不是 0

设计纪律
--------
* **不复制** InternVL 的 448 与占位符逻辑：那是模型专属，交给 processor。
* 缺帧不伪造：``None`` 项跳过图像、但在提示里明确标注第几帧缺失。
* 只缩不放：长边超限才等比缩小，不放大细节。
* 加载只走本地路径（``local_files_only=True``），不触网。
"""

from __future__ import annotations

import base64
import io
import json
import threading
import time

#: 单帧长边上限：预处理前先压到这个尺寸，避免把 1080p 原图直接塞进 processor
#: （processor 内部还会再缩到模型输入尺寸；提前缩只为省内存与解码时间）。
MAX_FRAME_SIDE = 1280

#: 生成上限缺省值：与 LocalTransformers 保持同一口径（约 250 汉字）。
DEFAULT_MAX_NEW_TOKENS = 200


def _extract_json(text):
    """从模型输出里抠出第一个完整 JSON 对象；失败返回 None。

    与 scam.models._extract_json 同语义（小模型常带前后缀说明文字）。
    """
    if not isinstance(text, str):
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None


def _bound_side(frame_bgr, max_side=MAX_FRAME_SIDE):
    """长边超过 max_side 时等比缩小；不放大。"""
    import cv2
    height, width = frame_bgr.shape[:2]
    side = max(height, width)
    if side <= max_side:
        return frame_bgr
    scale = max_side / float(side)
    return cv2.resize(frame_bgr,
                      (max(1, int(round(width * scale))),
                       max(1, int(round(height * scale)))),
                      interpolation=cv2.INTER_AREA)


def resolve_torch_device(device=None, *, torch_mod=None):
    """解析 PyTorch 推理设备。

    - None / ""：保持调用方默认（CPU），不隐式切换设备。
    - "auto"：优先 cuda，其次 Apple Silicon mps，最后 cpu。
    - "mps"：校验 torch.backends.mps.is_available()，不可用时 fail-closed 报错。
    """
    if device is None:
        return None
    text = str(device).strip().lower()
    if not text:
        return None
    if torch_mod is None:
        import torch as torch_mod
    mps_backend = getattr(getattr(torch_mod, "backends", None), "mps", None)
    mps_ok = bool(mps_backend is not None and mps_backend.is_available())
    if text == "auto":
        cuda = getattr(torch_mod, "cuda", None)
        if cuda is not None and cuda.is_available():
            return "cuda"
        if mps_ok:
            return "mps"
        return "cpu"
    if text == "mps" and not mps_ok:
        raise RuntimeError("PyTorch MPS 不可用（需 Apple Silicon macOS 与支持 MPS 的 PyTorch）")
    return text


class HFVisionProvider:
    """标准 Hugging Face 视觉语言模型（processor + generate）。

    与 ``LocalTransformers`` 并列；选择哪个由配置的 channel 决定。
    """

    name = "hf-vlm"

    #: 允许的精度档位（与 InternVL 通道同一命名，便于配置复用）
    DTYPE_CHOICES = ("float32", "bfloat16", "float16")

    def __init__(self, model_path, *, timeout=120,
                 max_new_tokens=DEFAULT_MAX_NEW_TOKENS,
                 max_frame_side=MAX_FRAME_SIDE, device=None,
                 dtype="float32"):
        if not model_path or not isinstance(model_path, str):
            raise ValueError("model_path 必须是非空字符串（本地 HF 快照目录）")
        self.model_path = model_path
        self.model_id = model_path.replace("\\", "/").split("/")[-1]
        self.timeout = timeout
        self.max_new_tokens = int(max_new_tokens or DEFAULT_MAX_NEW_TOKENS)
        self.max_frame_side = int(max_frame_side or MAX_FRAME_SIDE)
        self.device = device
        # 精度显式选择：缺省 fp32 与既有行为逐字节一致；选错档位当场报错，
        # 不静默降级——降级会让"为什么这么慢/这么糊"无法归因。
        text = str(dtype or "float32").strip().lower()
        if text not in self.DTYPE_CHOICES:
            raise ValueError(
                "不支持的 dtype %r（仅允许 %s）"
                % (dtype, "/".join(self.DTYPE_CHOICES)))
        self.dtype = text
        self._model = None
        self._processor = None
        self._load_lock = threading.Lock()
        self._load_error = None
        self._last_usage = {"input_tokens": None, "output_tokens": None,
                            "cache_hit_tokens": None, "cache_miss_tokens": None,
                            "reasoning_tokens": None, "source": "unavailable"}
        self._last_call_info = {}

    # ---- 装配 ---------------------------------------------------------

    def _ensure_loaded(self):
        """装配 processor 与模型；只读本地文件，不触网。

        失败**上抛**（L3 适配层据此判定 model_unavailable），不静默降级，
        也不自动换精度——那会让"为什么这么慢"变得无法归因。
        """
        if self._model is not None:
            return
        with self._load_lock:
            if self._model is not None:
                return
            try:
                import torch
                from transformers import AutoModelForImageTextToText, AutoProcessor

                processor = AutoProcessor.from_pretrained(
                    self.model_path, trust_remote_code=True,
                    local_files_only=True)
                torch_dtype = {"bfloat16": torch.bfloat16,
                               "float16": torch.float16}.get(
                                   self.dtype, torch.float32)
                model = AutoModelForImageTextToText.from_pretrained(
                    self.model_path, trust_remote_code=True,
                    local_files_only=True, low_cpu_mem_usage=True,
                    torch_dtype=torch_dtype)
                model.eval()
                resolved_device = resolve_torch_device(self.device, torch_mod=torch)
                if resolved_device:
                    model.to(resolved_device)
                self._resolved_device = resolved_device
                self._processor = processor
                self._model = model
                self._load_error = None
            except Exception as exc:  # noqa: BLE001 - 原样上抛给调用方分类
                self._load_error = exc
                raise

    def load(self, timeout_s=None):
        """显式预加载入口（与 LocalTransformers.load 对齐）。

        超时返回 False 且**如实**标注加载线程仍存活，绝不假装已停止。
        """
        if self._model is not None:
            return True
        if timeout_s is None or float(timeout_s) <= 0:
            self._ensure_loaded()
            return True
        done = threading.Event()
        box = {}

        def _run():
            try:
                self._ensure_loaded()
                box["ok"] = True
            except Exception as exc:  # noqa: BLE001
                box["error"] = exc
            finally:
                done.set()

        thread = threading.Thread(target=_run, name="scam-hf-vlm-load",
                                  daemon=True)
        thread.start()
        if done.wait(float(timeout_s)):
            if "error" in box:
                raise box["error"]
            return True
        return False

    def load_thread_alive(self):
        return any(t.name == "scam-hf-vlm-load" and t.is_alive()
                   for t in threading.enumerate())

    # ---- 推理 ---------------------------------------------------------

    def _messages(self, prompt, images, frames_meta):
        """把有序帧与提示组装成标准 chat messages。

        processor 负责把它渲染成模型自己的模板（含图像占位符），因此这里
        **不写任何模型专属占位符**——那正是本模块要摆脱的东西。
        """
        parts = []
        meta = list(frames_meta or [])
        for index in range(len(images)):
            label = "第%d帧" % (index + 1)
            info = meta[index] if index < len(meta) else None
            if isinstance(info, dict) and info:
                tags = []
                for key in ("branch", "frame_id", "t_capture_ms",
                            "timestamp_kind"):
                    if info.get(key) is not None:
                        tags.append("%s=%s" % (key, info[key]))
                if tags:
                    label += "[" + ";".join(tags) + "]"
            parts.append(label)
        text = prompt
        if parts:
            text = "\n".join(parts) + "\n\n" + prompt
        content = [{"type": "text", "text": text}]
        for image in images:
            content.append({"type": "image", "image": image})
        return [{"role": "user", "content": content}]

    def _run_generate(self, prompt, frames_b64, frames_meta=None):
        import torch
        from PIL import Image

        self._ensure_loaded()
        frames = list(frames_b64 or [])
        if not frames:
            raise ValueError("frames_b64 为空")

        images = []
        missing = []
        for index, item in enumerate(frames):
            if item is None:
                missing.append(index + 1)
                continue
            try:
                raw = base64.b64decode(item)
                image = Image.open(io.BytesIO(raw)).convert("RGB")
            except Exception as exc:
                raise ValueError("帧解码失败: %s" % (exc,)) from exc
            import numpy as np
            bounded = _bound_side(np.asarray(image)[:, :, ::-1],
                                  self.max_frame_side)
            images.append(Image.fromarray(bounded[:, :, ::-1]))
        if not images:
            raise ValueError("全部帧缺失（无实际图像输入）")

        note = prompt
        if missing:
            note = prompt + "\n\n（" + "、".join(
                "第%d帧缺失" % n for n in missing) + "，无图像输入）"
        messages = self._messages(note, images, frames_meta)

        chat_text = self._processor.apply_chat_template(
            messages, add_generation_prompt=True, tokenize=False)
        inputs = self._processor(text=[chat_text], images=images,
                                 return_tensors="pt", padding=True)
        target_device = getattr(self, "_resolved_device", None)
        if target_device and hasattr(inputs, "to"):
            inputs = inputs.to(target_device)
        with torch.no_grad():
            generated = self._model.generate(
                **inputs, max_new_tokens=self.max_new_tokens, do_sample=False)
        prompt_length = inputs["input_ids"].shape[-1]
        new_tokens = generated[:, prompt_length:]
        text = self._processor.batch_decode(
            new_tokens, skip_special_tokens=True)[0]

        self._last_call_info = {
            "frames_input": len(frames),
            "images_into_model": len(images),
            "missing_frame_positions": missing,
            "prompt_chars": len(prompt),
            "generated_tokens": int(new_tokens.shape[-1]),
        }
        extracted = _extract_json(text)
        return extracted if extracted else {"text": text.strip()}

    def understand(self, prompt, frames_b64, context=None, frames_meta=None):
        """失败返回 None（与既有 provider 的语义对齐）。"""
        try:
            return self._run_generate(prompt, frames_b64, frames_meta)
        except Exception:  # noqa: BLE001
            return None

    def understand_frames(self, prompt, frames_b64, frames_meta=None):
        """显式失败版本：异常上抛（供 L3 适配层分类）。"""
        started = time.monotonic()
        try:
            return self._run_generate(prompt, frames_b64, frames_meta)
        finally:
            self._last_usage = {"input_tokens": None, "output_tokens": None,
                                "cache_hit_tokens": None,
                                "cache_miss_tokens": None,
                                "reasoning_tokens": None,
                                "source": "unavailable"}
            self._last_call_info["elapsed_ms"] = round(
                (time.monotonic() - started) * 1000.0, 1)

    def understand_text(self, prompt, frames_b64=None, context=None):
        """纯文本调用（部分调用方需要）；无帧时按纯文本消息发送。"""
        return self.understand(prompt, frames_b64 or [], context)

    def last_usage(self):
        """本地推理的用量口径：**未知**（None），绝不是 0。"""
        return dict(self._last_usage)

    def call_info(self):
        return dict(self._last_call_info)


def build_hf_vision_provider(cfg):
    """从配置构造（``channel="hf-vlm"`` 的装配入口，唯一）。"""
    if not isinstance(cfg, dict):
        raise ValueError("配置必须是字典")
    return HFVisionProvider(
        cfg.get("model_path", ""),
        timeout=cfg.get("timeout", 120),
        max_new_tokens=cfg.get("max_new_tokens", DEFAULT_MAX_NEW_TOKENS),
        max_frame_side=cfg.get("max_frame_side", MAX_FRAME_SIDE),
        device=cfg.get("device"),
        dtype=cfg.get("dtype", "float32"))
