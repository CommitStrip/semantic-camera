"""l3_fallback.py —— 云端连续失败时自动回退到本地理解。

为什么需要：
云端通道省钱、更快、质量更好，但它依赖外网。网络抖动、额度耗尽、
密钥过期都会让它连续失败——而当前实现是"失败即无描述"，
用户配了云端之后，一旦外网不通，理解能力就整个没有了。

设计：**熔断器 + 半开重试**（不是简单 try/except 兜底）
- 连续失败达到阈值 → 打开熔断，之后直接走备用通道，不再尝试主通道；
  这样失败期间不会每次调用都白等一个网络超时；
- 冷却期满 → **半开**：只放一次真实请求去探主通道是否恢复；
  成功则合上熔断回到主通道，失败则继续熔断并重新计时。
- 每次结果都带回**实际使用的模型来源**，让上层的记录反映真实来源，
  绝不把回退后的描述记成云端产出的。

纪律：
- 熔断期间不产生任何"成功"假象：若备用通道也失败，照样如实失败；
- 状态变更只记计数与时间，不记录请求内容或密钥。
"""

from __future__ import annotations

import time

#: 连续失败多少次打开熔断。太少会被偶发抖动误触发，太多会白等很多次超时。
DEFAULT_FAIL_THRESHOLD = 3

#: 熔断打开后多久尝试恢复（秒）。
DEFAULT_COOLDOWN_S = 300.0


class FallbackVisionBackend:
    """主通道优先，连续失败后切备用通道，冷却后半开重试。"""

    def __init__(self, primary, secondary, *,
                 primary_ref=None, secondary_ref=None,
                 fail_threshold=DEFAULT_FAIL_THRESHOLD,
                 cooldown_s=DEFAULT_COOLDOWN_S,
                 clock=None):
        if primary is None or secondary is None:
            raise ValueError("回退后端需要同时提供主通道与备用通道")
        self.primary = primary
        self.secondary = secondary
        self.primary_ref = primary_ref or getattr(
            primary, "model_ref", "primary")
        self.secondary_ref = secondary_ref or getattr(
            secondary, "model_ref", "secondary")
        self.fail_threshold = max(1, int(fail_threshold))
        self.cooldown_s = max(0.0, float(cooldown_s))
        self._clock = clock or time.monotonic
        self._consecutive_failures = 0
        self._opened_at = None
        #: 可观测状态：给健康面/日志用，不含请求内容。
        self.stats = {"primary_ok": 0, "primary_fail": 0,
                      "secondary_ok": 0, "secondary_fail": 0,
                      "total_fail": 0}

    # -- 状态 ---------------------------------------------------------
    @property
    def circuit_open(self):
        """熔断是否处于打开（或冷却未满）状态。"""
        if self._opened_at is None:
            return False
        return (self._clock() - self._opened_at) < self.cooldown_s

    def snapshot(self):
        """可观测状态快照（不含任何请求内容或凭据）。"""
        return {"circuit_open": self.circuit_open,
                "consecutive_failures": self._consecutive_failures,
                "fail_threshold": self.fail_threshold,
                "cooldown_s": self.cooldown_s,
                "primary_ref": self.primary_ref,
                "secondary_ref": self.secondary_ref,
                **self.stats}

    # -- 接口 ---------------------------------------------------------
    def understand_frames(self, prompt, frames_bgr, frames_meta=None):
        """优先主通道；熔断期间走备用通道；结果带回实际来源。"""
        args = (prompt, frames_bgr, frames_meta)
        if not self.circuit_open:
            result = self._call(self.primary, args)
            if self._succeeded(result):
                self._consecutive_failures = 0
                self._opened_at = None
                self.stats["primary_ok"] += 1
                return self._tag(result, self.primary_ref)
            # 主通道失败：累计；达到阈值就打开熔断。
            self.stats["primary_fail"] += 1
            self._consecutive_failures += 1
            if self._consecutive_failures >= self.fail_threshold:
                self._opened_at = self._clock()
            # 本次仍尝试备用通道，不让这一条事件白丢。
            return self._try_secondary(args, result)

        # 熔断打开中：直接走备用通道。
        return self._try_secondary(args, None)

    def judge_text(self, prompt):
        """纯文本复核：主通道优先，失败再试备用通道；都不支持返回 None。"""
        order = ((self.secondary,) if self.circuit_open
                 else (self.primary, self.secondary))
        for backend in order:
            fn = getattr(backend, "judge_text", None)
            if not callable(fn):
                continue
            try:
                text = fn(prompt)
            except Exception:  # noqa: BLE001
                text = None
            if text:
                return text
        return None

    def _try_secondary(self, args, primary_result):
        result = self._call(self.secondary, args)
        if self._succeeded(result):
            self.stats["secondary_ok"] += 1
            return self._tag(result, self.secondary_ref)
        self.stats["secondary_fail"] += 1
        self.stats["total_fail"] += 1
        # 备用也失败：如实返回失败，并把主通道的原因也带上，便于诊断。
        reason = (result or {}).get("error") if isinstance(result, dict) else None
        primary_reason = (primary_result or {}).get("error") \
            if isinstance(primary_result, dict) else None
        detail = reason or primary_reason or "fallback_failed"
        if primary_reason and reason and primary_reason != reason:
            detail = "%s|primary=%s" % (reason, primary_reason)
        return {"error": detail}

    def _call(self, backend, args):
        """调用一个后端；异常一律压成 {"error": ...}，不让它穿透到调用方。

        回退链路必须能吸收后端抛出的任何异常（网络、编码、契约不符），
        否则"回退"就只是换了个地方崩。
        """
        try:
            return backend.understand_frames(*args)
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc) or type(exc).__name__}

    @staticmethod
    def _succeeded(result):
        if not isinstance(result, dict):
            return bool(result)
        if result.get("error"):
            return False
        return bool(result.get("text"))

    @staticmethod
    def _tag(result, model_ref):
        out = dict(result) if isinstance(result, dict) else {"text": str(result)}
        out["model_ref"] = model_ref
        return out

    def warmup(self, *, timeout_s=None):
        warm = getattr(self.primary, "warmup", None)
        if callable(warm):
            return warm(timeout_s=timeout_s)
        return {"ok": True}

    def close(self, *args, **kwargs):
        out = []
        for backend in (self.primary, self.secondary):
            closer = getattr(backend, "close", None)
            if callable(closer):
                try:
                    out.extend(closer(*args, **kwargs) or [])
                except Exception:  # noqa: BLE001
                    pass
        return out
