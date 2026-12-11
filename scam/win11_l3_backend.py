"""win11_l3_backend.py —— 本地 L3 多帧视觉理解适配器（离线校验 + 超时保护）。"""

from __future__ import annotations

import base64
import concurrent.futures
import gc
import os
import threading
import time
from typing import Any, Dict, List, Optional

from scam.win11_l3_contract import L3AdapterIsolated, L3ModelUnavailable, L3VisionModel

__all__ = [
    "LocalTransformersL3Backend",
    "L3InferTimeout",
    "L3InferFailed",
    "INFER_TIMEOUT_S_DEFAULT",
    "LOAD_TIMEOUT_S_DEFAULT",
    "TOTAL_TIMEOUT_S_DEFAULT",
]

INFER_TIMEOUT_S_DEFAULT = 120.0
LOAD_TIMEOUT_S_DEFAULT = 60.0
TOTAL_TIMEOUT_S_DEFAULT = 180.0

_BACKEND_CODES = frozenset({
    "model_unavailable", "backend_isolated", "timeout", "infer_failed",
    "load_timeout",
})


class L3InferTimeout(TimeoutError):
    code = "timeout"


class L3InferFailed(RuntimeError):
    code = "infer_failed"


def _alive_threads(executor: Optional[concurrent.futures.ThreadPoolExecutor]) -> int:
    if executor is None:
        return 0
    return sum(1 for t in (getattr(executor, "_threads", ()) or ()) if t.is_alive())


def _norm_meta(meta):
    if meta is None:
        return {}
    return dict(meta) if isinstance(meta, dict) else {"raw": str(meta)}


def _encode_jpeg_b64(frame_bgr) -> str:
    import cv2
    ok, buf = cv2.imencode(".jpg", frame_bgr)
    if not ok:
        raise ValueError("JPEG 编码失败")
    return base64.b64encode(buf.tobytes()).decode("ascii")


def _ref_code(value) -> str:
    if not value:
        return "model"
    code = os.path.basename(os.path.normpath(os.fspath(value)))
    return code or "model"


class LocalTransformersL3Backend(L3VisionModel):
    """L3 本地视觉理解适配器：委托 LocalTransformers/hf-vlm provider 执行多帧推理。"""

    def __init__(self, provider=None, *, model_path=None, timeout_s=TOTAL_TIMEOUT_S_DEFAULT,
                 infer_timeout_s=INFER_TIMEOUT_S_DEFAULT,
                 load_timeout_s=LOAD_TIMEOUT_S_DEFAULT, dtype=None,
                 precision_mode=None, attention_implementation=None,
                 vision_chunk_size=None, max_new_tokens=None,
                 device=None) -> None:
        if dtype is not None and str(dtype) not in ("float32", "bfloat16"):
            raise ValueError(
                f"专用适配（transformers 通道）不支持精度 {dtype!r}："
                "仅支持 'float32'/'bfloat16'，FP16 请改用 l3.channel=hf-vlm")
        if precision_mode is not None and precision_mode not in ("uniform", "mixed_vision_fp32"):
            raise ValueError("unsupported precision_mode")
        if precision_mode == "mixed_vision_fp32" and dtype != "bfloat16":
            raise ValueError("mixed_vision_fp32 requires explicit bfloat16 language dtype")
        if attention_implementation is not None and attention_implementation not in ("eager", "sdpa"):
            raise ValueError("unsupported attention_implementation")
        if vision_chunk_size is not None and (type(vision_chunk_size) is not int or vision_chunk_size != 1):
            raise ValueError("vision_chunk_size supports only explicit integer 1")

        self._provider_built_here = False
        if provider is None:
            if not model_path:
                raise ValueError(
                    "LocalTransformersL3Backend requires an injected provider or local model_path")
            options = {k: v for k, v in (
                ("precision_mode", precision_mode),
                ("attention_implementation", attention_implementation),
                ("vision_chunk_size", vision_chunk_size),
                ("max_new_tokens", max_new_tokens),
                ("device", device)) if v is not None}
            provider = self._build_provider(model_path, timeout_s, dtype, **options)
            self._provider_built_here = True

        declared_mode = getattr(provider, "precision_mode", "uniform")
        if precision_mode is not None and declared_mode != precision_mode:
            raise ValueError("injected provider precision_mode mismatch")
        self.precision_mode = declared_mode

        declared_attn = getattr(provider, "attention_implementation", None)
        if attention_implementation is not None and declared_attn != attention_implementation:
            raise ValueError("injected provider attention implementation mismatch")
        self.attention_implementation = declared_attn

        declared_chunk = getattr(provider, "vision_chunk_size", None)
        if vision_chunk_size is not None and (type(declared_chunk) is not int or declared_chunk != vision_chunk_size):
            raise ValueError("injected provider vision chunk size mismatch")
        self.vision_chunk_size = declared_chunk

        declared_dtype = getattr(provider, "dtype", None)
        if dtype is not None:
            if declared_dtype is None:
                raise ValueError(f"注入的 provider 未声明 dtype（{type(provider).__name__}）")
            if str(declared_dtype) != str(dtype):
                raise ValueError(f"dtype 不一致：请求 {dtype}，provider 声明 {declared_dtype}")
            self.dtype = str(dtype)
        else:
            self.dtype = str(declared_dtype) if declared_dtype is not None else "float32"

        self._max_new_tokens = int(max_new_tokens) if max_new_tokens else None
        self._provider = provider
        self._model_path = os.fspath(model_path) if model_path else None
        self.timeout_s = float(timeout_s) if timeout_s is not None and float(timeout_s) > 0 else None
        self.infer_timeout_s = float(infer_timeout_s) if infer_timeout_s is not None and float(infer_timeout_s) > 0 else None
        self._load_timeout_s = float(load_timeout_s) if load_timeout_s is not None and float(load_timeout_s) > 0 else None

        ref = getattr(provider, "model_id", None) or self._model_path
        self.model_ref = f"transformers/{_ref_code(ref)}"

        self._lock = threading.Lock()
        self._executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._provider_loaded = False
        self._phase = "unloaded"
        self._load_error: Optional[str] = None
        self._closed = False
        self._pending: List[concurrent.futures.Future] = []

    # -- 协议接口 -------------------------------------------------------------

    def understand_frames_measured(self, prompt, frames_bgr, frames_meta, measurement):
        return self._understand_frames(prompt, frames_bgr, frames_meta, measurement)

    def understand_frames(self, prompt, frames_bgr, frames_meta=None) -> dict:
        return self._understand_frames(prompt, frames_bgr, frames_meta)

    def warmup(self, *, timeout_s=None):
        try:
            import numpy as _np
            frame = _np.zeros((120, 160, 3), dtype=_np.uint8)
            self._understand_frames("warmup", [frame], None)
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": type(exc).__name__}

    def capabilities(self) -> Dict[str, Any]:
        return {
            "model_ref": self.model_ref,
            "backend": "transformers",
            "batch": {"supported": False, "reason": "provider_has_no_batch_api", "max_frames_per_call": 8},
            "parallel": {"supported": False, "reason": "single_worker_thread", "workers": 1},
            "infer_timeout_s": self.infer_timeout_s,
            "load_timeout_s": self._load_timeout_s,
            "timeout_s": self.timeout_s,
            "phase": self._phase,
        }

    def close(self, timeout_s: float = 5.0) -> Dict[str, Any]:
        with self._lock:
            self._closed = True
            self._phase = "isolated"
            pending = [f for f in self._pending if not f.done()]
            executor = self._executor
        deadline = time.monotonic() + max(float(timeout_s), 0.0)
        for fut in pending:
            rem = max(deadline - time.monotonic(), 0.0)
            try:
                fut.result(timeout=rem)
            except (Exception, concurrent.futures.CancelledError):
                pass
        still = [f for f in pending if not f.done()]
        if executor is not None:
            try:
                executor.shutdown(wait=not still)
            except Exception:
                pass
        self._release_provider()
        return {
            "closed": not still,
            "pending_calls": len(still),
            "threads_alive": _alive_threads(executor),
            "close_incomplete": bool(still),
        }

    def diagnostic(self) -> Dict[str, Any]:
        with self._lock:
            pending = [f for f in self._pending if not f.done()]
            return {
                "phase": self._phase,
                "load_stage": "done" if self._provider_loaded else None,
                "pending_calls": len(pending),
                "executor_threads_alive": _alive_threads(self._executor),
                "close_incomplete": bool(self._closed and pending),
                "load_error": self._load_error,
            }

    def last_usage(self):
        getter = getattr(self._provider, "last_usage", None)
        if callable(getter):
            try:
                return getter()
            except Exception:  # noqa: BLE001
                pass
        return {
            "input_tokens": None, "output_tokens": None,
            "cache_hit_tokens": None, "cache_miss_tokens": None,
            "reasoning_tokens": None, "source": "unavailable",
        }

    def snapshot(self) -> Dict[str, Any]:
        last_info = getattr(self._provider, "_last_call_info", None)
        last_call_dtypes = None
        if isinstance(last_info, dict):
            last_call_dtypes = {
                k: last_info[k]
                for k in ("dtype_requested", "model_dtype", "pixel_values_dtype",
                          "precision_mode", "component_dtypes")
                if last_info.get(k) is not None
            } or None
        diag = self.diagnostic()
        return {
            "model_ref": self.model_ref,
            "backend": "transformers",
            "dtype": self.dtype,
            "precision_mode": self.precision_mode,
            "attention_implementation": self.attention_implementation,
            "vision_chunk_size": self.vision_chunk_size,
            "last_call_dtypes": last_call_dtypes,
            "loaded": self._provider_loaded,
            "infer_timeout_s": self.infer_timeout_s,
            "load_timeout_s": self._load_timeout_s,
            "timeout_s": self.timeout_s,
            **diag,
        }

    # -- 内部实现 -------------------------------------------------------------

    @staticmethod
    def _build_provider(model_path, timeout_s, dtype=None, precision_mode=None,
                        attention_implementation=None, vision_chunk_size=None,
                        max_new_tokens=None, device=None):
        from scam.models import build_local_transformers
        timeout = int(timeout_s) if timeout_s is not None and float(timeout_s) > 0 else 120
        return build_local_transformers(
            os.fspath(model_path), timeout=timeout, dtype=dtype,
            precision_mode=precision_mode,
            attention_implementation=attention_implementation,
            vision_chunk_size=vision_chunk_size,
            max_new_tokens=max_new_tokens,
            device=device)

    def _get_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        with self._lock:
            if self._closed:
                raise L3AdapterIsolated("backend_isolated: backend is closed", details={"code": "backend_isolated"})
            if self._executor is None:
                self._executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="scam-l3-backend")
            return self._executor

    def _understand_frames(self, prompt, frames_bgr, frames_meta, measurement=None) -> dict:
        if self._closed:
            raise L3AdapterIsolated("backend_isolated: backend is closed", details={"code": "backend_isolated"})
        self._ensure_loaded()
        executor = self._get_executor()
        frames = list(frames_bgr) if frames_bgr is not None else []
        meta = [_norm_meta(m) for m in (frames_meta or ())]
        while len(meta) < len(frames):
            meta.append({})
        try:
            args = (prompt, frames, meta) if measurement is None else (prompt, frames, meta, measurement)
            fut = executor.submit(self._call_once, *args)
        except RuntimeError:
            raise L3AdapterIsolated("backend_isolated: executor is shut down", details={"code": "backend_isolated"}) from None
        with self._lock:
            self._pending = [f for f in self._pending if not f.done()] + [fut]
        try:
            return fut.result(timeout=self.infer_timeout_s)
        except TimeoutError:
            if fut.done():
                cause = fut.exception()
                raise L3InferFailed(f"infer_failed: upstream TimeoutError: {cause!r}") from cause
            if measurement is not None:
                measurement.timeout()
            raise L3InferTimeout(f"timeout: L3 understand_frames exceeded {self.infer_timeout_s}s") from None
        except Exception as exc:
            if getattr(exc, "code", None) in _BACKEND_CODES:
                raise
            raise L3InferFailed(f"infer_failed: {type(exc).__name__}: {exc}") from exc

    def _check_missing(self) -> List[str]:
        if not self._provider_built_here:
            return []
        mp = self._model_path or ""
        if not mp:
            return ["model_path is required"]
        if not os.path.exists(mp):
            return [f"model_path does not exist: {mp}"]
        if os.path.isdir(mp) and not os.path.isfile(os.path.join(mp, "config.json")):
            return [f"config.json not found under model_path: {mp}"]
        return []

    def _ensure_loaded(self) -> None:
        if self._provider_loaded:
            return
        missing = self._check_missing()
        if missing:
            raise L3ModelUnavailable(
                "model_unavailable: " + "; ".join(missing),
                details={"code": "model_unavailable", "missing": missing})
        executor = self._get_executor()
        with self._lock:
            if self._provider_loaded:
                return
            self._phase = "loading"
        load_fn = (getattr(self._provider, "load", None)
                   or getattr(self._provider, "_ensure_loaded", None)
                   or (lambda: None))
        fut = executor.submit(load_fn)
        try:
            fut.result(timeout=self._load_timeout_s)
        except TimeoutError:
            with self._lock:
                self._phase = "unloaded"
                self._load_error = f"LoadTimeout: exceeded {self._load_timeout_s}s"
            raise L3ModelUnavailable(
                f"load_timeout: L3 load exceeded {self._load_timeout_s}s",
                details={"code": "load_timeout", "timeout_s": self._load_timeout_s}) from None
        except Exception as exc:
            with self._lock:
                self._phase = "unloaded"
                self._load_error = f"{type(exc).__name__}: load failed"
            if getattr(exc, "code", None) in _BACKEND_CODES:
                raise
            raise L3ModelUnavailable(
                f"model_unavailable: {type(exc).__name__}: {exc}",
                details={"code": "model_unavailable", "missing": [f"{type(exc).__name__}: {exc}"]}) from exc
        with self._lock:
            self._provider_loaded = True
            self._phase = "ready"
            self._load_error = None

    def _call_once(self, prompt, frames_bgr, frames_meta, measurement=None) -> dict:
        if measurement is not None:
            measurement.emit("backend_preprocess_start")
        b64s = [None if f is None else _encode_jpeg_b64(f) for f in frames_bgr]
        if measurement is not None:
            measurement.emit("backend_preprocess_end")
            measurement.start_model()
        try:
            result = self._provider.understand_frames(prompt, b64s, frames_meta)
        except BaseException:
            if measurement is not None:
                measurement.finish_model(failed=True)
            raise
        if measurement is not None:
            measurement.finish_model()
        return result

    def _release_provider(self) -> bool:
        provider = getattr(self, "_provider", None)
        if provider is None:
            return False
        for name in ("close", "release", "unload"):
            method = getattr(provider, name, None)
            if callable(method):
                try:
                    method()
                except Exception:  # noqa: BLE001
                    pass
                break
        for name in list(vars(provider)) if hasattr(provider, "__dict__") else ():
            if any(tok in name.lower() for tok in ("model", "tokenizer", "processor", "pipe")):
                try:
                    setattr(provider, name, None)
                except Exception:  # noqa: BLE001
                    pass
        self._provider = None
        self._provider_loaded = False
        gc.collect()
        return True
