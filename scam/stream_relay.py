"""stream_relay.py —— 通用流中继接入接口 + 本地模拟验证支撑。

定位：**不建设云平台**，只提供"把一路进来、另一路出去"的最小可验证链路，
复用现有采集合同（open/read/close + stats），不另造解码/编码栈。

为什么需要这个接口：内网摄像机通常不允许公网直达。典型拓扑是

    摄像机 --RTMP/SRT--> 内网中继 --加密长连--> 云端中继 --HLS/FLV--> 观看端

本轮只实现**内网中继这一跳的接入面与本地模拟**：给定上游推流地址与下游
发布地址，用本机 ffmpeg 完成"收→转→发"，并验证：
  1. 中继后的读取仍然可被 CameraSource 解出帧（复用采集合同）；
  2. 断流后能恢复；
  3. 停止时只清理本对象创建的进程。

安全：不部署公网服务、不购买资源、不上传真实画面——模拟全程用 127.0.0.1
与合成/既有测试素材。真实云端部署需要用户明确选择供应商与授权。
"""

from __future__ import annotations

import subprocess
import threading
import time


#: 支持的中继方向：只做 RTMP/SRT/HTTP 这类可推可拉的组合。
PUSH_PROTOCOLS = ("rtmp", "srt")
PULL_PROTOCOLS = ("hls", "http-flv")


class RelayError(RuntimeError):
    """中继接入错误（配置不完整、ffmpeg 缺失、进程起不来）。"""

    def __init__(self, message, *, code="relay_error", details=None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


class RelayPlan:
    """一次中继的接入计划：上游(camera→relay) 与下游(relay→viewer)。

    只描述"怎么接"，不持有进程；进程由 RelayProcess 管。
    """

    __slots__ = ("upstream_url", "downstream_url", "upstream_protocol",
                 "downstream_protocol", "name")

    def __init__(self, *, upstream_url, downstream_url, name="relay"):
        from .stream_protocols import detect_protocol, redact_source
        self.upstream_url = str(upstream_url or "")
        self.downstream_url = str(downstream_url or "")
        self.name = str(name)
        self.upstream_protocol = detect_protocol(self.upstream_url)
        self.downstream_protocol = detect_protocol(self.downstream_url)
        if self.upstream_protocol is None:
            raise RelayError("上游地址协议无法识别", code="bad_upstream",
                             details={"masked": redact_source(
                                 self.upstream_url)})
        if self.downstream_protocol is None:
            raise RelayError("下游地址协议无法识别", code="bad_downstream",
                             details={"masked": redact_source(
                                 self.downstream_url)})

    def describe(self):
        """对外可展示（已脱敏），可安全进日志与界面。"""
        from .stream_protocols import redact_source
        return {"name": self.name,
                "upstream": {"protocol": self.upstream_protocol,
                             "masked": redact_source(self.upstream_url)},
                "downstream": {"protocol": self.downstream_protocol,
                               "masked": redact_source(
                                   self.downstream_url)}}


class RelayProcess:
    """一次真实的中继进程（本机 ffmpeg 收上游 → 发下游）。

    纪律（与 source.py 的 FfmpegPipeSource 一致）：
    - 只清理**自己创建的**进程，绝不按进程名扫描系统；
    - stderr 后台排空，避免管道缓冲写满导致 ffmpeg 卡死；
    - 停止时 terminate → wait → kill，有界。
    """

    _STDERR_KEEP = 8192

    def __init__(self, plan, *, ffmpeg=None, loglevel="warning"):
        if not isinstance(plan, RelayPlan):
            raise RelayError("plan 必须是 RelayPlan", code="bad_plan")
        self.plan = plan
        self._ffmpeg = ffmpeg
        self.loglevel = loglevel
        self._proc = None
        self._stderr_tail = bytearray()
        self._stop = None
        self._thread = None

    def _ffmpeg_path(self):
        if self._ffmpeg:
            return self._ffmpeg
        from .platform import find_ffmpeg
        return find_ffmpeg()

    def build_args(self, ffmpeg):
        """中继命令行：流拷贝优先（零转码成本），必要时才重编码。

        `-c copy` 能成立是因为上下游都是容器可承载的 H.264/AAC；
        若上游是 RTMP 且下游要 HLS，mp4 分片仍可 copy。
        拿不准时让 ffmpeg 自己协商，不做额外假设。
        """
        args = [ffmpeg, "-nostdin", "-loglevel", self.loglevel,
                "-rw_timeout", "10000000"]
        if str(self.plan.upstream_url).lower().startswith("rtsp://"):
            args += ["-rtsp_transport", "tcp"]
        args += ["-i", self.plan.upstream_url, "-c", "copy"]
        lower = str(self.plan.downstream_url).lower()
        if lower.startswith("rtmp://"):
            args += ["-f", "flv"]
        elif lower.startswith("srt://"):
            args += ["-f", "mpegts"]
        args.append(self.plan.downstream_url)
        return args

    def start(self):
        self.stop()
        ffmpeg = self._ffmpeg_path()
        if not ffmpeg:
            raise RelayError("本机未找到 ffmpeg", code="ffmpeg_missing")
        try:
            self._proc = subprocess.Popen(
                self.build_args(ffmpeg),
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                bufsize=0)
        except Exception as exc:  # noqa: BLE001
            raise RelayError("中继进程启动失败", code="spawn_failed",
                             details={"type": type(exc).__name__}) from None
        self._start_drain()
        return {"ok": True, "pid": self._proc.pid}

    def _start_drain(self):
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        self._stop = threading.Event()

        def _drain():
            buf = self._stderr_tail
            # 捕获到局部变量：stop() 会把 self._stop 置 None，
            # 线程若继续读 self._stop 会 AttributeError（已实测复现）。
            stop = self._stop
            while not stop.is_set():
                try:
                    chunk = proc.stderr.read(4096)
                except Exception:  # noqa: BLE001
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > self._STDERR_KEEP:
                    del buf[:len(buf) - self._STDERR_KEEP]

        self._thread = threading.Thread(target=_drain, name="relay-stderr",
                                        daemon=True)
        self._thread.start()

    @property
    def running(self):
        return self._proc is not None and self._proc.poll() is None

    def stderr_tail(self, limit=400):
        return bytes(self._stderr_tail[-limit:]).decode("utf-8",
                                                        "replace")

    def stop(self, *, timeout_s=3.0):
        """停止并回收**本对象创建的**进程。返回 {stopped, exitcode}。"""
        stop = self._stop
        self._stop = None
        if stop is not None:
            stop.set()
        proc = self._proc
        self._proc = None
        if proc is None:
            return {"stopped": False, "exitcode": None}
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            proc.terminate()
            proc.wait(timeout=timeout_s)
            return {"stopped": True, "exitcode": proc.returncode}
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.kill()
            proc.wait(timeout=timeout_s)
        except Exception:  # noqa: BLE001
            pass
        return {"stopped": True, "exitcode": proc.returncode}