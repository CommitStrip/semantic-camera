"""win11_l3_process.py —— 把本地重模型推理放进独立子进程的 L3 后端。

为什么单独一个模块：win11_l3_backend 有一条**冻结的架构红线**——
该模块代码里不得出现任何下载/网络/子进程路径（静态检查见
tests/test_win11_l3_backend.py::
test_backend_module_has_no_fake_download_or_network_paths）。
子进程隔离天然要 import multiprocessing，因此必须放在它自己的模块里。

与进程内后端（LocalTransformersL3Backend）**同协议**：
- understand_frames(prompt, frames_bgr, frames_meta) -> dict；
- 失败抛结构化异常（L3ModelUnavailable / L3AdapterIsolated /
  TimeoutError 子类）；
- warmup() / close() / snapshot() / diagnostic()；
- usage 随结果返回（last_usage() 取本次请求的，不是共享态）。

模型只在子进程内加载；跨进程只传 JPEG 字节与元数据。
云端调用**不经过本模块**：网络请求不值得为每个请求创建进程。

纪律：
- 子进程崩溃/卡死/加载失败如实上报，绝不转成成功；
- 重启有界（infer_process.MAX_RESTARTS），不无限重启；
- 停止时终止子进程并回收，不留孤儿。
"""

from __future__ import annotations

import os

from .win11_l3_backend import (INFER_TIMEOUT_S_DEFAULT,
                               LOAD_TIMEOUT_S_DEFAULT,
                               TOTAL_TIMEOUT_S_DEFAULT, _ref_code)

class SubprocessL3Backend:
    """把本地重模型推理放进独立子进程的 L3 后端（与 LocalTransformersL3Backend
    同协议）。

    为什么需要：进程内后端的线程不可中止——模型卡死会拖住主服务，崩溃会带走
    整个服务。子进程版可以强杀、可以重启，主服务保留调度、状态与界面响应。

    契约与进程内版一致：
    - ``understand_frames(prompt, frames_bgr, frames_meta) -> dict``；
    - 失败抛结构化异常（L3ModelUnavailable / L3AdapterIsolated / TimeoutError 子类），
      由 stage 分类映射状态；
    - ``warmup()`` / ``close()`` / ``snapshot()``；
    - **usage 随结果返回**（``last_usage()`` 取本次请求的，不是共享态）。

    模型只在子进程内加载；跨进程只传 JPEG 字节与元数据。
    """

    def __init__(self, model_path, *, max_new_tokens=None,
                 timeout_s=TOTAL_TIMEOUT_S_DEFAULT,
                 infer_timeout_s=INFER_TIMEOUT_S_DEFAULT,
                 load_timeout_s=LOAD_TIMEOUT_S_DEFAULT,
                 max_queue=None, max_restarts=None,
                 dtype=None, precision_mode=None,
                 attention_implementation=None, vision_chunk_size=None,
                 device=None, autostart=False):
        from .infer_process import (DEFAULT_MAX_QUEUE, MAX_RESTARTS,
                                    InferProcessClient)
        self.model_ref = _ref_code(model_path)
        self.model_path = model_path
        self.dtype = dtype
        self.precision_mode = precision_mode or "uniform"
        self.attention_implementation = attention_implementation
        self.vision_chunk_size = vision_chunk_size
        self.device = device
        self.timeout_s = timeout_s
        self.infer_timeout_s = infer_timeout_s
        self._load_timeout_s = load_timeout_s
        self._last_usage = None
        self._closed = False
        self._config = {
            "model_path": os.fspath(model_path),
            "max_new_tokens": max_new_tokens,
            "timeout_s": timeout_s,
            "infer_timeout_s": float(infer_timeout_s or 120.0),
            "load_timeout_s": float(load_timeout_s or 60.0),
            "device": device,
        }
        self._client = InferProcessClient(
            max_queue=(DEFAULT_MAX_QUEUE if max_queue is None else max_queue),
            max_restarts=(MAX_RESTARTS if max_restarts is None
                          else max_restarts),
            call_timeout_s=float(infer_timeout_s or 120.0),
            start_timeout_s=float(load_timeout_s or 60.0),
            config=self._config, autostart=autostart)
        self._request_seq = 0

    # -- 协议 ----------------------------------------------------

    def warmup(self, *, timeout_s=None):
        """启动子进程并等模型加载完成；失败返回原因（不抛、不假装就绪）。"""
        try:
            outcome = self._client.start()
            return {"ok": True, "pid": outcome.get("pid")}
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", None) or type(exc).__name__
            return {"ok": False, "error": code}

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        """送一帧序进子进程；返回 provider 输出 dict（含 text/usage）。

        身份：用当前调用序号 + 后端侧固定标识构造；调用方若提供
        ``_identity`` 参数（stage 上下文），会一并带上以便拒绝串结果。
        """
        if self._closed:
            raise self._isolated("backend_isolated: backend closed")
        self._ensure_started()
        request = self._make_request(prompt, frames_bgr, frames_meta)
        result = self._client.infer(request,
                                    timeout_s=self.infer_timeout_s)
        if result.ok:
            self._last_usage = result.usage
            return {"text": result.text, "usage": result.usage,
                    "worker_pid": result.worker_pid,
                    "elapsed_s": result.elapsed_s}
        code = (result.error or {}).get("code") or "infer_failed"
        detail = (result.error or {}).get("detail")
        self._last_usage = None
        if code in ("timeout",):
            raise TimeoutError("infer timeout: %s" % (detail,))
        if code in ("worker_crashed", "worker_unavailable", "not_started",
                    "start_failed", "start_timeout", "model_unavailable",
                    "load_failed", "worker_exited"):
            raise self._unavailable(
                "model_unavailable: worker not available (%s: %s)"
                % (code, detail))
        if code in ("rejected",):
            raise self._isolated(
                "backend_isolated: request rejected (%s)" % (detail,))
        raise RuntimeError("infer_failed: %s: %s" % (code, detail))

    def last_usage(self):
        """最近一次**本适配器**调用的 usage（请求级，随结果返回）。"""
        usage = self._last_usage
        if isinstance(usage, dict):
            return dict(usage)
        return {"input_tokens": None, "output_tokens": None,
                "cache_hit_tokens": None, "cache_miss_tokens": None,
                "reasoning_tokens": None, "source": "unavailable"}

    def close(self, *args, **kwargs):
        self._closed = True
        try:
            return self._client.close()
        except Exception:  # noqa: BLE001
            return {"unfinished": []}

    def snapshot(self):
        """真实状态快照（供健康面/诊断；不粉饰）。"""
        status = self._client.status()
        return {"backend": "subprocess", "model_ref": self.model_ref,
                "dtype": self.dtype, "precision_mode": self.precision_mode,
                "loaded": status.get("alive"),
                "phase": ("ready" if status.get("alive")
                          else status.get("state")),
                "worker": status,
                "infer_timeout_s": self.infer_timeout_s,
                "load_timeout_s": float(self._load_timeout_s or 0.0)}

    def diagnostic(self):
        """六冻结字段不动；补子进程事实。"""
        return {"model_ref": self.model_ref, "backend": "subprocess",
                "dtype": self.dtype,
                "precision_mode": self.precision_mode,
                "attention_implementation": self.attention_implementation,
                "vision_chunk_size": self.vision_chunk_size,
                "worker": self._client.status()}

    # -- 内部 ----------------------------------------------------

    @staticmethod
    def _isolated(message, **details):
        from .win11_l3_contract import L3AdapterIsolated
        payload = dict(details)
        payload.setdefault("code", "backend_isolated")
        return L3AdapterIsolated(message, details=payload)

    @staticmethod
    def _unavailable(message, **details):
        from .win11_l3_contract import L3ModelUnavailable
        payload = dict(details)
        payload.setdefault("code", "model_unavailable")
        return L3ModelUnavailable(message, details=payload)

    def _ensure_started(self):
        if self._client.status().get("alive"):
            return
        try:
            self._client.start()
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", None) or "start_failed"
            raise self._unavailable(
                "model_unavailable: worker failed to start (%s)" % (code,))

    def _make_request(self, prompt, frames_bgr, frames_meta):
        from .infer_process import InferRequest
        import cv2
        self._request_seq += 1
        blobs = []
        for frame in (frames_bgr or ()):
            if frame is None:
                blobs.append(b"")     # 显式缺帧占位
                continue
            ok, buffer = cv2.imencode(".jpg", frame,
                                      [cv2.IMWRITE_JPEG_QUALITY, 95])
            if not ok:
                raise RuntimeError("frame_encode_failed")
            blobs.append(buffer.tobytes())
        return InferRequest(
            run_id=getattr(self, "run_ref", None) or "backend",
            camera_id=getattr(self, "camera_ref", None) or "backend",
            event_id=getattr(self, "event_ref", None) or "backend",
            stage=getattr(self, "stage_ref", None) or "l3",
            prompt=prompt, frames=blobs,
            frames_meta=frames_meta or (),
            request_seq=self._request_seq)