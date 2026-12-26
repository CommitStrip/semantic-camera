"""infer_process.py —— 本地重模型推理的独立子进程隔离。

为什么需要：本地视觉模型（InternVL）原本在**主服务进程内的专属线程**里
加载与推理。模型卡死时无法强杀（线程不可中止），主服务的健康面与界面响应
会被一并拖住；崩溃则直接带走整个服务。

设计要点（不另起框架，复用既有进程管理）：
- Windows 兼容：multiprocessing 用 spawn 上下文（Windows 只有 spawn），
  入口带 __main__ 保护，子进程 import 本模块不会再起一层；
- 模型只在**子进程内**加载，绝不跨进程传模型实例/GPU 对象；管道里只走
  可序列化的字节（JPEG/b64 与元数据）；
- 请求/结果按身份五元 (run_id, camera_id, event_id, stage, request_seq)
  严格绑定，身份不符或运行已换代的结果一律拒绝；
- 队列有界：满了明确背压（accepted=False + 原因），不静默丢已接受任务；
- 重启次数有界；崩溃/超时/加载失败如实上报，绝不转成成功；
- 停止时终止子进程并回收，不留孤儿（Windows 下并入 kill-on-close job）。

云端调用不经过本模块：网络请求不值得为每个请求创建进程。
"""

from __future__ import annotations

import base64
import multiprocessing
import queue as queue_mod
import sys
import threading
import time
import traceback

#: 有界重启：超过即停止重启并如实报错，绝不无限重启。
MAX_RESTARTS = 3

#: 子进程默认队列上限（请求数）。
DEFAULT_MAX_QUEUE = 8

#: 单次推理的默认等待上限（秒）。
DEFAULT_CALL_TIMEOUT_S = 180.0

#: 等待子进程就绪（模型加载完成）的上限。
DEFAULT_START_TIMEOUT_S = 180.0


class IsolationError(RuntimeError):
    """子进程隔离层错误（身份不符、进程不可用、重启超限等）。"""

    def __init__(self, message, *, code="isolation_error", details=None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def _as_bytes(item):
    """帧既可传 bytes 也可传 b64 str；统一成 bytes 过管道。"""
    if isinstance(item, (bytes, bytearray, memoryview)):
        return bytes(item)
    if isinstance(item, str):
        return item.encode("ascii")
    raise TypeError(
        "frame must be bytes or ascii str, got %r" % (type(item).__name__,))


class InferRequest:
    """一次推理请求：携带完整身份 + 可序列化材料。"""

    __slots__ = ("run_id", "camera_id", "event_id", "stage",
                 "prompt", "frames", "frames_meta", "request_seq")

    def __init__(self, *, run_id, camera_id, event_id, stage, prompt,
                 frames, frames_meta, request_seq):
        self.run_id = str(run_id)
        self.camera_id = str(camera_id)
        self.event_id = str(event_id)
        self.stage = str(stage)
        self.prompt = str(prompt or "")
        self.frames = [_as_bytes(f) for f in (frames or ())]
        self.frames_meta = [dict(m) if isinstance(m, dict) else {}
                            for m in (frames_meta or ())]
        self.request_seq = int(request_seq)

    @property
    def identity(self):
        return (self.run_id, self.camera_id, self.event_id, self.stage,
                self.request_seq)

    def to_wire(self):
        """转成可跨进程传输的 dict（只有原始字节与元数据）。"""
        return {"run_id": self.run_id, "camera_id": self.camera_id,
                "event_id": self.event_id, "stage": self.stage,
                "prompt": self.prompt,
                "frames": [base64.b64encode(f).decode("ascii")
                           for f in self.frames],
                "frames_meta": self.frames_meta,
                "request_seq": self.request_seq}

    @classmethod
    def from_wire(cls, payload):
        return cls(run_id=payload["run_id"], camera_id=payload["camera_id"],
                   event_id=payload["event_id"], stage=payload["stage"],
                   prompt=payload.get("prompt") or "",
                   frames=[base64.b64decode(f)
                           for f in payload.get("frames") or ()],
                   frames_meta=payload.get("frames_meta") or (),
                   request_seq=payload.get("request_seq", 0))


class InferResult:
    """一次推理结果：身份与请求对齐 + 结果/用量/错误三者分开。

    usage 是**请求级**的（随结果一起回来），并发时不依赖任何共享 last。
    """

    __slots__ = ("run_id", "camera_id", "event_id", "stage", "request_seq",
                 "ok", "text", "usage", "error", "elapsed_s", "worker_pid")

    def __init__(self, *, run_id, camera_id, event_id, stage, request_seq,
                 ok, text, usage, error, elapsed_s=None, worker_pid=None):
        self.run_id = str(run_id)
        self.camera_id = str(camera_id)
        self.event_id = str(event_id)
        self.stage = str(stage)
        self.request_seq = int(request_seq)
        self.ok = bool(ok)
        self.text = text or ""
        self.usage = usage
        self.error = error
        self.elapsed_s = elapsed_s
        self.worker_pid = worker_pid

    @property
    def identity(self):
        return (self.run_id, self.camera_id, self.event_id, self.stage,
                self.request_seq)

    @classmethod
    def failure(cls, *, request, code, detail=None, elapsed_s=None,
                worker_pid=None):
        """失败结果：ok 恒 False，**绝不**能变成成功。"""
        return cls(run_id=request.run_id, camera_id=request.camera_id,
                   event_id=request.event_id, stage=request.stage,
                   request_seq=request.request_seq, ok=False, text="",
                   usage=None, error={"code": code, "detail": detail},
                   elapsed_s=elapsed_s, worker_pid=worker_pid)

    def to_wire(self):
        return {"run_id": self.run_id, "camera_id": self.camera_id,
                "event_id": self.event_id, "stage": self.stage,
                "request_seq": self.request_seq, "ok": self.ok,
                "text": self.text, "usage": self.usage,
                "error": self.error, "elapsed_s": self.elapsed_s,
                "worker_pid": self.worker_pid}

    @classmethod
    def from_wire(cls, payload):
        return cls(run_id=payload.get("run_id"),
                   camera_id=payload.get("camera_id"),
                   event_id=payload.get("event_id"),
                   stage=payload.get("stage"),
                   request_seq=payload.get("request_seq") or 0,
                   ok=payload.get("ok"), text=payload.get("text"),
                   usage=payload.get("usage"),
                   error=payload.get("error"),
                   elapsed_s=payload.get("elapsed_s"),
                   worker_pid=payload.get("worker_pid"))


def check_result_identity(request, result):
    """结果必须与请求同身份；否则抛 IsolationError（不发布污染结果）。"""
    if request.identity != result.identity:
        raise IsolationError(
            "result identity mismatch: request=%r result=%r"
            % (request.identity, result.identity),
            code="identity_mismatch",
            details={"request": list(request.identity),
                     "result": list(result.identity)})


def _worker_main(conn, config):
    """子进程入口：**只在这里**加载模型并逐条推理。

    协议（双向，全部可序列化）：
      父 -> 子: {"kind": "request", "request": <wire>}
                {"kind": "shutdown"}
      子 -> 父: {"kind": "ready", "pid": n} 或 {"kind": "ready_failed", ...}
                {"kind": "result", "result": <wire>}

    模型对象绝不离开本函数作用域——跨进程传模型实例在 Windows 上必然失败。
    """
    import os as _os
    pid = _os.getpid()
    backend = None
    try:
        provider = _build_provider(config)
        warm = getattr(provider, "warmup", None)
        if callable(warm):
            outcome = warm() or {}
            if not outcome.get("ok"):
                conn.send({"kind": "ready_failed",
                           "error": {"code": "model_unavailable",
                                     "detail": str(outcome.get("error")
                                                 or "warmup_failed")},
                           "pid": pid})
                return
        backend = provider
        conn.send({"kind": "ready", "pid": pid})
    except BaseException as exc:
        try:
            conn.send({"kind": "ready_failed",
                       "error": {"code": "load_failed",
                                 "detail": "%s: %s" % (type(exc).__name__,
                                                       str(exc)[:200])},
                       "pid": pid})
        except Exception:
            pass
        return

    while True:
        try:
            message = conn.recv()
        except (EOFError, OSError):
            break
        if not isinstance(message, dict):
            continue
        kind = message.get("kind")
        if kind == "shutdown":
            break
        if kind != "request":
            continue
        request = InferRequest.from_wire(message["request"])
        started = time.time()
        try:
            frames_bgr = [_decode_frame(blob) for blob in request.frames]
            output = backend.understand_frames(
                request.prompt, frames_bgr, request.frames_meta)
            text = ""
            usage = None
            if isinstance(output, dict):
                text = output.get("text") or ""
                usage = output.get("usage")
            if not text:
                result = InferResult.failure(
                    request=request, code="empty_text",
                    elapsed_s=round(time.time() - started, 3),
                    worker_pid=pid)
            else:
                result = InferResult(
                    run_id=request.run_id, camera_id=request.camera_id,
                    event_id=request.event_id, stage=request.stage,
                    request_seq=request.request_seq, ok=True, text=text,
                    usage=usage, error=None,
                    elapsed_s=round(time.time() - started, 3),
                    worker_pid=pid)
        except BaseException as exc:
            result = InferResult.failure(
                request=request, code="infer_failed",
                detail="%s: %s" % (type(exc).__name__, str(exc)[:200]),
                elapsed_s=round(time.time() - started, 3), worker_pid=pid)
        try:
            conn.send({"kind": "result", "result": result.to_wire()})
        except (BrokenPipeError, OSError):
            break

    try:
        closer = getattr(backend, "close", None)
        if callable(closer):
            closer()
    except Exception:
        pass


def _decode_frame(blob):
    """JPEG 字节 -> BGR ndarray。空字节表示缺帧，返回 None。"""
    import cv2
    import numpy as np
    if not blob:
        return None
    array = np.frombuffer(blob, dtype=np.uint8)
    return cv2.imdecode(array, cv2.IMREAD_COLOR)


def _build_provider(config):
    """在子进程内构造模型 provider（延迟加载，绝不跨进程传递）。

    ``provider_kind`` 只用于测试注入假后端：默认（缺省或 "local"）走真实
    本地模型；"fake" 用确定性的假后端，**进程/管道/绑定仍是真实的**。
    生产配置不会带这个键，因此不会误用假模型。
    """
    kind = str(config.get("provider_kind") or "local")
    if kind == "fake":
        return _FakeWorkerProvider(config)
    from .win11_l3_backend import LocalTransformersL3Backend
    model_path = config.get("model_path")
    if not model_path:
        raise IsolationError("model_path required", code="bad_config")
    return LocalTransformersL3Backend(
        model_path=model_path,
        max_new_tokens=config.get("max_new_tokens"),
        timeout_s=float(config.get("timeout_s") or 180.0),
        infer_timeout_s=float(config.get("infer_timeout_s") or 120.0),
        load_timeout_s=float(config.get("load_timeout_s") or 60.0),
        device=config.get("device"))


class _FakeWorkerProvider:
    """仅测试用：确定性的假后端（不是模型，不参与生产）。

    行为由配置控制，用来构造各类失败场景：
      - ``fake_fail_load``: warmup 失败 -> 子进程报 ready_failed
      - ``fake_raise``: 推理抛异常
      - ``fake_sleep_s``: 推理先睡若干秒（用于超时/卡死）
      - ``fake_echo_prompt``: 在返回文本里带上 prompt（用于并发配对验证）
    """

    def __init__(self, config):
        self._config = dict(config or {})

    def warmup(self):
        if self._config.get("fake_fail_load"):
            return {"ok": False, "error": "fake_load_failure"}
        return {"ok": True}

    def understand_frames(self, prompt, frames_bgr, frames_meta):
        delay = float(self._config.get("fake_sleep_s") or 0.0)
        if delay > 0:
            time.sleep(delay)
        if self._config.get("fake_raise"):
            raise RuntimeError("fake inference failure")
        n = len([f for f in (frames_bgr or ()) if f is not None])
        text = "fake:%s:frames=%d" % (prompt, n)
        if self._config.get("fake_echo_prompt"):
            text = "echo:%s" % (prompt,)
        return {"text": text,
                "usage": {"input_tokens": 10 * max(1, n),
                          "output_tokens": 3, "source": "provider"}}

    def close(self):
        return None


class InferProcessClient:
    """主服务侧客户端：管子进程生命周期、有界队列、请求/结果配对。

    并发安全：内部一把锁保护状态，结果按身份**精确配对**——
    同一个 request_seq 只接受一次结果，身份不符或已换代的结果直接丢弃。
    """

    def __init__(self, *, max_queue=DEFAULT_MAX_QUEUE,
                 max_restarts=MAX_RESTARTS,
                 call_timeout_s=DEFAULT_CALL_TIMEOUT_S,
                 start_timeout_s=DEFAULT_START_TIMEOUT_S,
                 config=None, autostart=True):
        self.max_queue = int(max_queue)
        self.max_restarts = int(max_restarts)
        self.call_timeout_s = float(call_timeout_s)
        self.start_timeout_s = float(start_timeout_s)
        self.config = dict(config or {})
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._process = None
        self._conn = None
        self._receiver = None
        self._closing = False
        self._restarts = 0
        self._seq = 0
        self._inflight = {}          # request_seq -> InferRequest
        self._results = {}           # request_seq -> InferResult
        self._inbox = queue_mod.Queue()
        self._state = "stopped"
        self._pid = None
        self._start_error = None
        self._queued = 0
        self._restart_refused = False
        if autostart:
            self.start()

    # -- 生命周期 ------------------------------------------------

    def start(self):
        """启动工作子进程并等待就绪；失败抛 IsolationError（不假装就绪）。"""
        with self._lock:
            if self._closing:
                raise IsolationError("client is closing",
                                     code="client_closing")
            if self._process is not None and self._process.is_alive():
                return {"ok": True, "pid": self._pid, "reused": True}
            self._state = "starting"
            self._start_error = None
        conn_parent, conn_child = multiprocessing.Pipe(duplex=True)
        ctx = multiprocessing.get_context("spawn")
        process = ctx.Process(
            target=_worker_main, args=(conn_child, self.config),
            name="scam-infer-worker", daemon=True)
        process.start()
        with self._lock:
            self._process = process
            self._conn = conn_parent
            self._pid = process.pid
        conn_child.close()
        # 等就绪（加载可能很慢；期间主服务仍可响应）
        ready = None
        deadline = time.monotonic() + self.start_timeout_s
        try:
            while time.monotonic() < deadline:
                if not process.is_alive():
                    break
                if conn_parent.poll(0.2):
                    ready = conn_parent.recv()
                    break
        except (EOFError, OSError) as exc:
            ready = {"kind": "ready_failed",
                     "error": {"code": "ipc_failed", "detail": str(exc)[:120]}}
        if not isinstance(ready, dict) or ready.get("kind") != "ready":
            detail = None
            code = "start_failed"
            if isinstance(ready, dict):
                error = ready.get("error") or {}
                code = error.get("code") or code
                detail = error.get("detail")
            elif process.is_alive():
                code = "start_timeout"
            else:
                code = "worker_exited"
                detail = "exitcode=%s" % (process.exitcode,)
            self._stop_process(force=True)
            with self._lock:
                self._state = "failed"
                self._start_error = {"code": code, "detail": detail}
            raise IsolationError(
                "inference worker failed to start: %s" % (code,),
                code=code, details={"detail": detail})
        with self._lock:
            self._state = "ready"
            self._pid = ready.get("pid") or process.pid
        receiver = threading.Thread(target=self._receive_loop,
                                     name="infer-recv", daemon=True)
        self._receiver = receiver
        receiver.start()
        return {"ok": True, "pid": self._pid, "reused": False}

    # -- 收发 ----------------------------------------------------

    def _receive_loop(self):
        """接收结果并**精确配对**：只接受本次在途请求的身份。"""
        conn = self._conn
        while True:
            try:
                message = conn.recv()
            except (EOFError, OSError):
                break
            except Exception:
                break
            if not isinstance(message, dict):
                continue
            if message.get("kind") != "result":
                continue
            try:
                result = InferResult.from_wire(message.get("result") or {})
            except Exception:
                continue
            with self._cond:
                request = self._inflight.get(result.request_seq)
                if request is None:
                    # 未知 or 已结算的 seq：迟到/重复结果，丢弃
                    self._discarded = getattr(self, "_discarded", 0) + 1
                    continue
                if request.identity != result.identity:
                    # 身份不符：污染结果，丢弃并让等待方超时失败
                    self._discarded = getattr(self, "_discarded", 0) + 1
                    continue
                self._results[result.request_seq] = result
                self._cond.notify_all()

    def submit(self, request):
        """提交一次推理；返回 {accepted, reason, ...}（**不阻塞**）。

        背压：队列已满或未就绪时返回 accepted=False 并说明原因，
        **绝不静默丢弃已接受的任务**。
        """
        with self._lock:
            if self._closing:
                return {"accepted": False, "reason": "client_closing"}
            healthy = (self._state == "ready"
                       and self._process is not None
                       and self._process.is_alive())
            if not healthy:
                reason = ("not_started" if self._state == "stopped"
                          else "worker_unavailable")
                return {"accepted": False, "reason": reason,
                        "state": self._state}
            if len(self._inflight) >= self.max_queue:
                return {"accepted": False, "reason": "backpressure",
                        "inflight": len(self._inflight),
                        "max_queue": self.max_queue}
            self._seq += 1
            seq = self._seq
            # 请求身份里的 request_seq 由客户端统一分配，避免调用方伪造
            request.request_seq = seq
            self._inflight[seq] = request
            conn = self._conn
        try:
            conn.send({"kind": "request", "request": request.to_wire()})
        except (BrokenPipeError, OSError) as exc:
            with self._lock:
                self._inflight.pop(seq, None)
            return {"accepted": False, "reason": "ipc_failed",
                    "detail": type(exc).__name__}
        return {"accepted": True, "request_seq": seq}

    def wait(self, request, timeout_s=None):
        """等待某次请求的结果；超时或进程死亡都返回**失败结果**。

        身份不符、旧运行迟到、进程崩溃一律不转成成功。
        """
        timeout = (self.call_timeout_s if timeout_s is None
                   else float(timeout_s))
        deadline = time.monotonic() + timeout
        seq = request.request_seq
        with self._cond:
            while seq not in self._results:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._inflight.pop(seq, None)
                    return InferResult.failure(
                        request=request, code="timeout",
                        detail="waited %.1fs" % timeout)
                process = self._process
                if process is not None and not process.is_alive():
                    self._inflight.pop(seq, None)
                    return InferResult.failure(
                        request=request, code="worker_crashed",
                        detail="exitcode=%s" % (process.exitcode,))
                self._cond.wait(min(remaining, 0.2))
            result = self._results.pop(seq)
            self._inflight.pop(seq, None)
            return result

    def infer(self, request, timeout_s=None):
        """提交 + 等待的组合；返回 InferResult（失败也是结果，不抛）。"""
        outcome = self.submit(request)
        if not outcome.get("accepted"):
            return InferResult.failure(
                request=request, code="rejected",
                detail=str(outcome.get("reason")))
        return self.wait(request, timeout_s=timeout_s)

    # -- 崩溃与重启 ----------------------------------------------

    def note_worker_death(self, detail=None):
        """登记一次工作进程死亡；重启**有界**，超限即拒绝。"""
        with self._lock:
            if self._closing:
                return {"restart": False, "reason": "client_closing"}
            if self._restarts >= self.max_restarts:
                self._state = "failed"
                self._restart_refused = True
                return {"restart": False,
                        "reason": "restart_limit_reached",
                        "restarts": self._restarts,
                        "detail": detail}
            self._restarts += 1
            attempt = self._restarts
        self._stop_process(force=True)
        try:
            self.start()
            return {"restart": True, "attempt": attempt}
        except IsolationError as exc:
            with self._lock:
                self._state = "failed"
            return {"restart": False, "reason": exc.code,
                    "attempt": attempt}

    def status(self):
        """真实状态快照（供健康面展示，不粉饰）。"""
        with self._lock:
            process = self._process
            alive = bool(process is not None and process.is_alive())
            return {"state": self._state, "pid": self._pid,
                    "alive": alive, "inflight": len(self._inflight),
                    "max_queue": self.max_queue,
                    "queued_results": len(self._results),
                    "restarts": self._restarts,
                    "max_restarts": self.max_restarts,
                    "restart_refused": self._restart_refused,
                    "discarded_results": getattr(self, "_discarded", 0),
                    "start_error": self._start_error}

    def _stop_process(self, *, force):
        with self._lock:
            process = self._process
            conn = self._conn
            self._process = None
            self._conn = None
        try:
            if conn is not None:
                if not force:
                    try:
                        conn.send({"kind": "shutdown"})
                    except Exception:
                        pass
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception:
            pass
        if process is None:
            return
        try:
            process.join(timeout=3.0 if not force else 0.5)
        except Exception:
            pass
        if process.is_alive():
            try:
                process.terminate()
                process.join(timeout=3.0)
            except Exception:
                pass
        if process.is_alive():
            try:
                process.kill()
                process.join(timeout=2.0)
            except Exception:
                pass

    def close(self, *, drain_timeout_s=5.0):
        """停止：拒绝新请求、等在途收尾、终止子进程；不留孤儿。

        已接受但未完成的任务**不静默丢弃**：返回未完成清单。
        """
        with self._lock:
            self._closing = True
            pending = list(self._inflight.values())
            self._state = "closing"
        deadline = time.monotonic() + max(0.0, float(drain_timeout_s))
        with self._cond:
            while self._inflight and time.monotonic() < deadline:
                self._cond.wait(0.1)
            unfinished = list(self._inflight.values())
        self._stop_process(force=True)
        with self._lock:
            self._state = "stopped"
            self._inflight.clear()
        return {"unfinished": [
            {"run_id": r.run_id, "event_id": r.event_id,
             "stage": r.stage, "request_seq": r.request_seq}
            for r in unfinished]}


if __name__ == "__main__":
    # 入口保护：子进程以 spawn 启动时 import 本模块不会再起一层；
    # 直接运行本文件只做一次自检，不启动服务。
    multiprocessing.freeze_support()
    print("infer_process: worker module; import and use InferProcessClient")