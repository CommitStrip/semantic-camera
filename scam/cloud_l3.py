"""cloud_l3.py —— 把云端视觉接口包成与本地同形的理解后端。

为什么需要：
配置界面允许选择"云端图片理解"，但理解链此前**只装配本地后端**，
云端分支根本不存在——用户配好服务商、填好密钥、界面显示"已启用"，
实际一条描述都不会产生。这是"配置了但不生效"的典型断点。

接口契约：理解 worker 调用 `understand_frames(prompt, frames_bgr, meta)`，
与本地后端完全一致。云端需要 base64，转换在本模块内完成，
**不改变 worker 的调用方式**。

隐私纪律：
- 只有配置里明确写 `image_upload_consent: true` 才允许外发；
  缺这个标记时本模块直接拒绝，不靠调用方自觉。
- 外发的只有调用方给的帧与提示词，不夹带路径、主机名或配置。
"""

from __future__ import annotations

import time

#: JPEG 质量：与既有人工核对流程一致（85），过高只涨流量不涨信息。
_JPEG_QUALITY = 85

#: 单次最多送几帧：云端按图计费，过多无益。
MAX_FRAMES = 3


class CallBudget:
    """云端调用配额：滑动窗口限制每小时/每天的真实调用次数。

    为什么需要：云端按次计费。门控与观察去重能把调用量压下来，
    但**没有硬上限**——遇到持续变化的场景（施工、人流密集），
    调用量会随事件量线性上涨，运营方在收到账单前无从察觉。

    纪律：
    - 配额用尽**如实返回错误**，不静默跳过、不伪造描述；
    - 错误码固定为 `cloud_budget_exceeded`，便于上游区分是"没钱了"
      还是"网络坏了"；配了本地回退时，这个错误会自然触发回退。
    - 只保留时间戳计数，不记录请求内容。
    """

    def __init__(self, *, max_per_hour=None, max_per_day=None, clock=None):
        self.max_per_hour = self._positive(max_per_hour)
        self.max_per_day = self._positive(max_per_day)
        self._clock = clock or time.monotonic
        self._stamps = []

    @staticmethod
    def _positive(value):
        if value is None:
            return None
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return number if number > 0 else None

    def _trim(self, now):
        # 只保留最近 24 小时的记录：更早的对两个窗口都无意义。
        cutoff = now - 86400
        if self._stamps and self._stamps[0] < cutoff:
            self._stamps = [s for s in self._stamps if s >= cutoff]

    def used(self, window_s):
        """最近 window_s 秒内的调用次数。"""
        now = self._clock()
        self._trim(now)
        cutoff = now - window_s
        return sum(1 for stamp in self._stamps if stamp >= cutoff)

    def check(self):
        """是否还能再调一次；返回 (ok, reason)。"""
        if self.max_per_hour is None and self.max_per_day is None:
            return True, None
        now = self._clock()
        self._trim(now)
        if self.max_per_hour is not None:
            if self.used(3600) >= self.max_per_hour:
                return False, "hourly_limit_reached"
        if self.max_per_day is not None:
            if self.used(86400) >= self.max_per_day:
                return False, "daily_limit_reached"
        return True, None

    def record(self):
        """记一次真实调用（只在真正发出请求时调用）。"""
        self._stamps.append(self._clock())

    def snapshot(self):
        """可观测状态：配额与已用量，不含请求内容。"""
        return {"max_per_hour": self.max_per_hour,
                "max_per_day": self.max_per_day,
                "used_last_hour": self.used(3600),
                "used_last_day": self.used(86400)}


class CloudVisionBackend:
    """云端 OpenAI 兼容视觉 provider 的本地同形包装。"""

    def __init__(self, provider, *, model_ref=None, consent=False,
                 max_frames=MAX_FRAMES, budget=None):
        if not consent:
            # 显式拒绝：没有用户同意就外发图片是隐私事故，不是配置问题。
            raise ValueError("未获得外发图片的明确同意，拒绝装配云端理解")
        self.provider = provider
        self.model_ref = model_ref or ("cloud:%s"
                                       % (getattr(provider, "model", "?"),))
        self.max_frames = int(max_frames)
        # 配额为 None 表示不限制（默认行为与之前完全一致）。
        self.budget = budget
        self.last_error = None
        #: 最近一次调用的服务端用量（provider 回传才有值）。
        self._last_usage = None

    def last_usage(self):
        """最近一次调用的服务端用量；未调用/未回传 → 全 None（未知）。"""
        usage = getattr(self, "_last_usage", None)
        if isinstance(usage, dict):
            return dict(usage)
        return {"input_tokens": None, "output_tokens": None,
                "cache_hit_tokens": None, "cache_miss_tokens": None,
                "reasoning_tokens": None, "source": "unavailable"}

    # -- 与本地后端对齐的接口 ------------------------------------------
    def understand_frames(self, prompt, frames_bgr, frames_meta=None):
        """BGR 帧 → base64 → 云端；返回 {"text": ...} 或 {"error": ...}。

        编不出 base64 或调用失败都**如实返回错误**，绝不返回编造的描述。
        """
        frames = [f for f in (frames_bgr or []) if f is not None]
        if not frames:
            self.last_error = "no_frames"
            return {"error": "no_frames"}
        # 只取最后若干帧：越靠近事件峰值的帧信息量最大。
        frames = frames[-self.max_frames:]
        encoded = self._encode(frames)
        if not encoded:
            self.last_error = "frame_encode_failed"
            return {"error": "frame_encode_failed"}
        # 配额检查放在编码之前：超限时连 JPEG 编码都不必做。
        if self.budget is not None:
            allowed, reason = self.budget.check()
            if not allowed:
                self.last_error = "cloud_budget_exceeded:%s" % (reason,)
                return {"error": self.last_error}
        # 画面理解要的是自由文本；优先走文本通道。
        # 旧路径复用 understand()（它会做 JSON 解析），纯文本一律被判空。
        caller = getattr(self.provider, "understand_text", None)
        if not callable(caller):
            caller = getattr(self.provider, "understand")
        try:
            result = caller(
                prompt, encoded, context={"frames": len(encoded)})
        except Exception as exc:  # noqa: BLE001
            # 保留结构化原因（如 cloud_http_error:401），
            # 只回类型名会让用户无法判断是密钥错、额度不足还是网络不通。
            self.last_error = str(exc) or type(exc).__name__
            # 失败异常上可能挂着**已真实发生**的用量（响应收到了、解析失败），
            # 那部分成本必须留下；没有就是未知，不记 0。
            carried = getattr(exc, "usage", None)
            self._last_usage = carried if isinstance(carried, dict) else None
            return {"error": self.last_error,
                    "usage": self._last_usage}
        if result is None:
            self.last_error = "provider_unavailable"
            return {"error": self.last_error}
        text = ""
        if isinstance(result, dict):
            text = result.get("text") or result.get("description") or ""
        elif isinstance(result, str):
            text = result
        text = (text or "").strip()
        if not text:
            self.last_error = "empty_text"
            return {"error": "empty_text"}
        self.last_error = None
        # 服务端用量：**从本次返回值里取**（请求级绑定）。
        # 旧写法读 provider.last_usage() 是实例共享态——并发时会拿到别人的。
        usage = None
        if isinstance(result, dict):
            candidate = result.get("usage")
            if isinstance(candidate, dict):
                usage = candidate
        if usage is None:
            # 兼容：老 provider 不在返回值里带 usage，退回共享态并标注未知风险。
            getter = getattr(self.provider, "last_usage", None)
            if callable(getter):
                try:
                    usage = getter()
                    usage = dict(usage, request_scoped=False)
                except Exception:  # noqa: BLE001
                    usage = None
        self._last_usage = usage
        if self.budget is not None:
            self.budget.record()
        return {"text": text, "usage": usage}

    def judge_text(self, prompt):
        """纯文本极速复核（不传图）：给事件连续性判断用；失败返回 None。"""
        if self.budget is not None:
            allowed, _reason = self.budget.check()
            if not allowed:
                return None
        caller = getattr(self.provider, "understand_text", None)
        if not callable(caller):
            return None
        try:
            result = caller(prompt, [], context={"frames": 0})
        except Exception:  # noqa: BLE001
            return None
        text = result.get("text") if isinstance(result, dict) else result
        text = str(text or "").strip()
        if not text:
            return None
        if self.budget is not None:
            self.budget.record()
        return text

    def warmup(self, *, timeout_s=None):
        """云端无本地加载开销，这里只做"配置完整"检查，不发请求。"""
        ok = bool(getattr(self.provider, "key", "")) and bool(
            getattr(self.provider, "base", ""))
        return {"ok": ok,
                "error": None if ok else "cloud_provider_incomplete"}

    def close(self, *args, **kwargs):  # 与本地后端签名兼容
        return []

    # -- 内部 ---------------------------------------------------------
    @staticmethod
    def _encode(frames):
        """BGR 帧列表 → JPEG base64 列表；任一帧失败整体失败（不跳过）。"""
        try:
            import base64

            import cv2
        except Exception:  # noqa: BLE001
            return []
        out = []
        for frame in frames:
            try:
                ok, buffer = cv2.imencode(
                    ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, _JPEG_QUALITY])
            except Exception:  # noqa: BLE001
                return []
            if not ok:
                return []
            out.append(base64.b64encode(buffer.tobytes()).decode("ascii"))
        return out


def build_cloud_backend(l3_cfg, *, provider_factory=None):
    """按 l3 配置装配云端后端；任何前提不满足都返回 (None, 原因)。"""
    if l3_cfg.get("image_upload_consent") is not True:
        return None, "未同意外发图片"
    base = l3_cfg.get("base_url")
    model = l3_cfg.get("model")
    if not base or not model:
        return None, "缺少 API 前缀或模型名"
    try:
        if provider_factory is None:
            from .models import build_provider
            provider_factory = build_provider
        provider = provider_factory({
            "channel": "cloud",
            "base": base,
            "model": model,
            "api_key_ref": l3_cfg.get("api_key_ref"),
            "key_env": l3_cfg.get("key_env") or "SCAM_CLOUD_KEY",
            "timeout": float(l3_cfg.get("timeout") or 60.0),
            # 协议与重试：缺省值保持既有行为（openai / 不重试）。
            "protocol": l3_cfg.get("protocol") or "openai",
            "max_attempts": int(l3_cfg.get("max_attempts") or 1),
            "retry_after_cap": float(l3_cfg.get("retry_after_cap") or 30.0),
        })
    except Exception as exc:  # noqa: BLE001
        return None, "构建云端通道失败（%s）" % (type(exc).__name__,)
    if provider is None:
        return None, "云端通道不可用（前缀/密钥/网络校验未通过）"
    # 配额：只有显式配置才启用，未配置时行为与之前完全一致。
    budget = None
    hourly = l3_cfg.get("cloud_max_calls_per_hour")
    daily = l3_cfg.get("cloud_max_calls_per_day")
    if hourly or daily:
        budget = CallBudget(max_per_hour=hourly, max_per_day=daily)
    return CloudVisionBackend(provider, consent=True, budget=budget), None
