"""source.py —— 相机源接入：优先薄封装 vus FrameSource（RTSP/文件/相机）。

vus 缺席时自动回退 cv2.VideoCapture 本地实现（断流重连由本模块承担）——
快系统安装不依赖 vus。read 失败计数供看门狗；统一开关接口。

停止合同（收敛设计 §7）：所有退避与节拍等待必须可被 stop_event 打断，
禁止裸 time.sleep；相机线程收到停止信号后应在有界时间内退出。
"""

import threading
import time


class _Cv2Source:
    """vus 缺席时的本地回退源：cv2.VideoCapture + 有界退避重连。

    读失败（含文件 EOF、设备掉线）必须 release 后重建，绝不原地永久失败；
    重连退避指数增长但封顶 30s，文件源重建成功不额外等待（EOF 循环回放）。
    stats 暴露确定性计数：open_failures / reconnects / read_failures / last_frame_ts。

    realtime=True（文件源值守）：按视频 fps 节拍喂帧。文件读得比实时快得多，
    不节流会把机器跑满（实测文件源值守吃满约 7 个核）；节流后与实时流等价。

    stop_event：所有等待改用 event.wait(timeout)，停止信号到达后立即返回
    失败，不再等满退避窗。
    """

    FALLBACK_FPS = 25.0

    def __init__(self, url, reconnect_delay=2.0, realtime=False,
                 stop_event=None):
        self.url = url
        self.reconnect_delay = reconnect_delay
        self.realtime = bool(realtime)
        self.stop_event = stop_event
        self.cap = None
        self.open_failures = 0
        self.reconnects = 0
        self.read_failures = 0
        self.last_frame_ts = None
        self._backoff_step = 0
        self._fps = 0.0
        self._next_deadline = None

    def open(self):
        import cv2
        raw = str(self.url)
        target = int(raw) if raw.isdigit() else self.url
        self.cap = cv2.VideoCapture(target)
        ok = bool(self.cap.isOpened())
        if not ok:
            self.open_failures += 1
            self.cap.release()
            self.cap = None
            return ok
        self._fps = self._read_fps()
        self._next_deadline = None
        return ok

    def _read_fps(self):
        try:
            fps = float(self.cap.get(5))        # cv2.CAP_PROP_FPS
        except Exception:
            fps = 0.0
        return fps if fps and fps > 0.1 else self.FALLBACK_FPS

    def _wait(self, seconds):
        """可被停止信号打断的等待；返回 False 表示已请求停止。

        正常运行时使用标准库 time.sleep，保持既有节拍语义与测试可观察性；
        仅在显式注入 stop_event 时改用可中断的 event.wait()。
        """
        if self.stop_event is None:
            time.sleep(seconds)
            return True
        return not self.stop_event.wait(seconds)

    def _pace(self):
        """按 fps 节拍等待到下一帧时刻；落后超过 1 秒则丢弃追赶（不补偿）。"""
        if not self.realtime or self.cap is None:
            return
        fps = self._fps or self.FALLBACK_FPS
        now = time.monotonic()
        if self._next_deadline is None:
            self._next_deadline = now
        self._next_deadline += 1.0 / fps
        delay = self._next_deadline - now
        if delay <= -1.0:
            self._next_deadline = now
        elif delay > 0:
            self._wait(delay)

    def _release(self):
        if self.cap is not None:
            self.cap.release()
        self.cap = None

    def read(self):
        if self.stop_event is not None and self.stop_event.is_set():
            return False, None, None
        if self.cap is None:
            if not self._wait(min(
                    self.reconnect_delay * (2 ** self._backoff_step), 30.0)):
                return False, None, None
            if not self.open():
                self._backoff_step = min(self._backoff_step + 1, 5)
                return False, None, None
            self._backoff_step = 0
        ok, frame = self.cap.read()
        if not ok:
            # 读失败：释放重建。重建成功立即补读一次（文件 EOF 即回绕到首帧）；
            # 重建失败按有界指数退避等待，退避封顶 30s。
            self.read_failures += 1
            self._release()
            self.reconnects += 1
            if not self.open():
                self._backoff_step = min(self._backoff_step + 1, 5)
                self._wait(min(self.reconnect_delay *
                               (2 ** self._backoff_step), 30.0))
                return False, None, None
            ok, frame = self.cap.read()
            if not ok:
                return False, None, None
        self.last_frame_ts = time.time()
        self._pace()
        return True, frame, self.last_frame_ts

    def close(self):
        self._release()

    @property
    def stats(self):
        return {"open_failures": self.open_failures,
                "reconnects": self.reconnects,
                "read_failures": self.read_failures,
                "last_frame_ts": self.last_frame_ts,
                # OpenCV only timestamps after the host receives the frame.
                # This must never be presented as capture-time latency evidence.
                "timestamp_kind": "host_receive"}


class FfmpegPipeSource:
    """用系统 ffmpeg 做协议解码，rawvideo 管道喂帧。

    为什么需要它：cv2 内置 FFmpeg **不带 libsrt**（本轮实测：cv2 打开 srt://
    直接失败，而同机 ffmpeg 9.0.1 能正常解出 1920x1080）。SRT 只能走这条路。

    契约与 _Cv2Source 一致：open() / read() -> (ok, frame, ts) / close()；
    断流重连有界退避且可被 stop_event 打断；stats 计数口径相同。

    纪律：
- ffmpeg 进程只由本对象持有，close() 必须回收，绝不遗留孤儿；
- stderr 只保留有限尾部用于诊断，且**先脱敏**再暴露；
- 重连只是重新拉流，**不等于**重新触发检测（调用方按变化触发判断）。
    """

    #: stderr 只保留最近这么多字节供诊断（避免长跑吃内存）。
    _STDERR_KEEP = 8192

    def __init__(self, url, *, width=0, height=0, reconnect_delay=2.0,
                 max_reconnects=0, stop_event=None, ffmpeg=None,
                 read_timeout_s=20.0):
        self.url = url
        #: 单次读的等待上限：对端连着但不再出数据时必须能超时返回。
        self.read_timeout_s = max(0.1, float(read_timeout_s))
        self._stderr_tail = bytearray()
        self._stderr_thread = None
        self._stderr_stop = None
        #: 连接代次：每次重连 +1。调用方据此识别"跨重连的帧"，
        #: 避免把旧连接的残留帧当成新证据。
        self.generation = 0
        #: 在途读线程（超时后可能仍阻塞；下次读前必须确认已退出）。
        self._reader_thread = None
        #: close() 时有界回收失败（如实记录，不假装清理干净）。
        self.reader_leaked = False
        self.reconnect_delay = reconnect_delay
        self.max_reconnects = max_reconnects
        self.stop_event = stop_event
        self._ffmpeg = ffmpeg
        self._proc = None
        self._width = int(width)
        self._height = int(height)
        self.open_failures = 0
        self.reconnects = 0
        self.read_failures = 0
        self.last_frame_ts = None
        self.last_error = None
        self._backoff_step = 0
        from .stream_protocols import Backoff
        self._backoff = Backoff(initial_s=max(0.5, float(reconnect_delay)),
                                max_s=30.0, stop_event=stop_event)

    def _ffmpeg_path(self):
        if self._ffmpeg:
            return self._ffmpeg
        from .platform import find_ffmpeg
        return find_ffmpeg()

    def _build_args(self, ffmpeg):
        """ffmpeg 命令行：低延迟 + rawvideo bgr24 输出到 stdout。

        参数刻意保守：nobuffer/low_delay 降低首帧延迟；
        rw_timeout 让断流能被上层感知而不是永久挂住。
        输出尺寸给了就缩放（下游按固定尺寸处理更省内存）。
        """
        # 实测教训：`-fflags nobuffer` 会让 SRT 复用在起播阶段就 I/O error
        # （同参数下 B/C/D 三组对照：只有带 nobuffer 的失败）。
        # 因此这里**不加** nobuffer/low_delay；首帧延迟略高但能稳定出帧。
        args = [ffmpeg, "-nostdin", "-loglevel", "error",
                "-rw_timeout", "10000000"]
        lowered = str(self.url).lower()
        if lowered.startswith("rtsp://"):
            args += ["-rtsp_transport", "tcp"]
        args += ["-i", self.url,
                 "-f", "rawvideo", "-pix_fmt", "bgr24"]
        if self._width > 0 and self._height > 0:
            args += ["-vf", "scale=%d:%d" % (self._width, self._height)]
        args.append("-")
        return args

    def open(self):
        self.close()
        ffmpeg = self._ffmpeg_path()
        if not ffmpeg:
            self.open_failures += 1
            self.last_error = "ffmpeg_missing"
            return False
        import subprocess
        try:
            self._proc = subprocess.Popen(
                self._build_args(ffmpeg),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0)
        except Exception as exc:  # noqa: BLE001
            self.open_failures += 1
            self.last_error = type(exc).__name__
            self._proc = None
            return False
        # 起进程后立刻开始排空 stderr，不等出错才读。
        self._start_stderr_drain()
        return True

    def _start_stderr_drain(self):
        """持续排空 stderr（后台线程）。

        为什么必须排空：ffmpeg 的 stderr 是普通管道，Windows 管道缓冲约
        64KB。写满后 ffmpeg 自己会阻塞在写日志上，表现为"连着但不出帧"
        ——看起来像对端卡住，实际是本进程没读。

        只保留最近 8KB 供诊断，其余丢弃（避免长时间运行吃内存）。
        """
        proc = self._proc
        if proc is None:
            return
        stream = getattr(proc, "stderr", None)
        if stream is None:
            return
        self._stderr_stop = threading.Event()

        def _drain():
            buf = self._stderr_tail
            # 捕获局部引用：close() 会把 _stderr_stop 置 None。
            stop = self._stderr_stop
            while not stop.is_set():
                try:
                    chunk = stream.read(4096)
                except Exception:  # noqa: BLE001
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > self._STDERR_KEEP:
                    del buf[:len(buf) - self._STDERR_KEEP]

        thread = threading.Thread(target=_drain, name="ffmpeg-stderr",
                                  daemon=True)
        self._stderr_thread = thread
        thread.start()

    def _break_pipe(self):
        """关闭本对象持有的读管道，让阻塞中的 read 立即返回/抛错。

        只碰自己的 proc.stdout；不扫描、不终止任何其他进程。
        这是"线程可回收"的前提：管道不关，阻塞读永远不会醒。
        """
        proc = self._proc
        if proc is None:
            return
        stream = getattr(proc, "stdout", None)
        if stream is None:
            return
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass

    def _read_with_timeout(self, n):
        """带超时与可取消的读：对端连着不出数据时不会永久阻塞。

        做法：把阻塞读放到工作线程，主线程在超时窗内轮询；超时或收到
        停止信号就返回 None（调用方据此报 read_timeout/stalled）。
        工作线程无法强杀，因此**不 join**，只让它随进程/管道关闭自然退出；
        这不影响正确性——返回值由超时规则决定，不由线程何时醒来决定。
        """
        proc = self._proc
        if proc is None:
            return b""
        stream = proc.stdout
        box = {}

        def _do_read():
            try:
                box["data"] = stream.read(n)
            except Exception as exc:  # noqa: BLE001
                box["error"] = exc

        worker = threading.Thread(target=_do_read, name="ffmpeg-read",
                                  daemon=True)
        # 记录在途读线程：超时返回后它可能仍阻塞在 read 上。
        # 下一次读之前必须确认它已经退出，否则会累积线程（每帧一个），
        # 且两个线程同时读同一管道会把字节流拆坏。
        previous = self._reader_thread
        if previous is not None and previous.is_alive():
            previous.join(0.5)
            if previous.is_alive():
                # 上一读仍卡着：**先强拆管道**把阻塞的 read 打断，再判失败。
                # 只报 read_thread_stuck 而不处理，会让线程永久挂着——
                # 那是故障状态，不是资源清理完成（第 12 轮修正）。
                self._break_pipe()
                previous.join(0.5)
                if previous.is_alive():
                    self.last_error = "read_thread_stuck"
                    return None
        self._reader_thread = worker
        worker.start()
        deadline = time.monotonic() + self.read_timeout_s
        while True:
            worker.join(0.05)
            if not worker.is_alive():
                break
            if self.stop_event is not None and self.stop_event.is_set():
                self.last_error = "stalled"
                return None
            if time.monotonic() >= deadline:
                self.last_error = "read_timeout"
                return None
        if "error" in box:
            raise box["error"]
        return box.get("data", b"")
    def _frame_size(self):
        return self._width * self._height * 3

    def read(self):
        """读一帧；断流时按有界退避重连并如实计失败。"""
        if self.stop_event is not None and self.stop_event.is_set():
            return False, None, None
        if self._width <= 0 or self._height <= 0:
            # 未知尺寸时无法按 rawvideo 定长读取，必须先探测。
            self.last_error = "size_required"
            return False, None, None
        import numpy as np
        expected = self._frame_size()
        if self._proc is None or self._proc.poll() is not None:
            self.read_failures += 1
            self.reconnects += 1
            # 先换代次再重建：即使重建失败，调用方也能看出这不是旧连接。
            self.generation += 1
            if not self._backoff.wait():
                return False, None, None
            if not self.open():
                self._backoff_step = min(self._backoff_step + 1, 5)
                return False, None, None
            self._backoff.reset()
        # 管道读**不保证**一次给满 expected 字节：实测首次只到 32KB。
        # 必须循环累积到整帧，否则会被误判成断流。
        raw = b""
        try:
            while len(raw) < expected:
                chunk = self._read_with_timeout(expected - len(raw))
                if chunk is None:
                    # 超时或被停止：不把半帧当帧，也不无限等下去。
                    self.read_failures += 1
                    self.close()
                    return False, None, None
                if not chunk:
                    break
                raw += chunk
        except Exception as exc:  # noqa: BLE001
            self.read_failures += 1
            self.last_error = type(exc).__name__
            self.close()
            return False, None, None
        if len(raw) < expected:
            self.read_failures += 1
            # stderr 由后台线程持续排空，这里只取它留下的尾部，
            # **不再直接 read**（会与排空线程抢，且可能永久阻塞）。
            tail = bytes(self._stderr_tail[-400:])
            text = tail.decode("utf-8", "replace").strip()[:200]
            if text:
                self.last_error = text
            elif not self.last_error:
                self.last_error = "short_read"
            self.close()
            return False, None, None
        frame = np.frombuffer(raw, np.uint8).reshape(
            (self._height, self._width, 3)).copy()
        self.last_frame_ts = time.time()
        return True, frame, self.last_frame_ts

    def close(self):
        """回收 ffmpeg：先 terminate，超时不退再 kill；绝不遗留孤儿。

        只清理**本对象自己创建**的进程（持有 proc 句柄），不按进程名扫描，
        因此不会影响用户或其他应用里的其他 ffmpeg 进程。
        """
        stop = self._stderr_stop
        self._stderr_stop = None
        if stop is not None:
            stop.set()
        proc = self._proc
        self._proc = None
        # 关管道**先于**清引用：阻塞中的 read 需要管道关闭才会返回/抛错。
        if proc is not None:
            stream = getattr(proc, "stdout", None)
            if stream is not None:
                try:
                    stream.close()
                except Exception:  # noqa: BLE001
                    pass
        # 有界回收读线程：管道已关，正常情况很快退出。
        reader = self._reader_thread
        self._reader_thread = None
        if reader is not None and reader.is_alive():
            reader.join(2.0)
            if reader.is_alive():
                self.reader_leaked = True
        if proc is None:
            return
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:  # noqa: BLE001
                pass
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            pass
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                pass

    @property
    def stats(self):
        return {"open_failures": self.open_failures,
                "reconnects": self.reconnects,
                "read_failures": self.read_failures,
                "last_frame_ts": self.last_frame_ts,
                "last_error": self.last_error,
                "generation": self.generation,
                "reader_leaked": self.reader_leaked,
                "timestamp_kind": "host_receive"}

class CameraSource:
    """一路相机源。source_kind: rtsp | file | camera。"""

    def __init__(self, camera_id, source_url, source_kind="rtsp",
                 reconnect_delay=2.0, max_reconnects=0, stop_event=None):
        self.camera_id = camera_id
        self.source_url = source_url
        self.source_kind = source_kind
        self.reconnect_delay = reconnect_delay
        self.max_reconnects = max_reconnects
        self.stop_event = stop_event
        self._src = None
        self.read_failures = 0
        # 文件源片尾回绕计数：vus FileSource 是有限回放源，读到片尾返回失败且
        # 不自行回绕；值守语义要求继续值守，由本类重开后回到首帧。
        self.eof_reopens = 0
        # vus 三类源全部用 time.monotonic() 打点（直播语义、抗时钟跳变）；
        # 首次成功读帧时锚定 (单调, 墙钟) 原点，把单调时间映射回墙钟序列。
        self._vus_monotonic = False
        self._mono_anchor = None
        self._wall_anchor = None
        #: 文件源最近一帧的媒体偏移（秒）。监视模式下事件时间用主机接收时刻，
        #: 媒体偏移另存备查，不再被当成单调时钟换算。
        self.last_media_offset = None
        self._last_read_clock = None
        self._needs_reanchor = False
        self._source_reconnects = None

    def _build(self):
        self._vus_monotonic = False
        # 额外流协议（RTMP/HLS/HTTP-FLV/SRT）：先看 URL 属于哪种协议。
        # （source_kind 仍是 rtsp/file/camera；协议由 URL 决定，避免再造一套源类型）
        protocol = self._stream_protocol()
        if protocol is not None:
            return self._build_stream_source(protocol)
        try:
            from vus.source import (RTSPSource, FileSource,
                                    CameraSource as VusCamera)
        except ImportError:
            return _Cv2Source(self.source_url, self.reconnect_delay,
                              realtime=self.source_kind == "file",
                              stop_event=self.stop_event)
        # vus 的 RTSP/相机源用 time.monotonic() 打点；文件源的时间戳是
        # 媒体偏移（帧号/fps），不是单调时钟，不能按单调时钟换算。
        self._vus_monotonic = self.source_kind != "file"
        if self.source_kind == "rtsp":
            return RTSPSource(self.source_url,
                              reconnect_delay=self.reconnect_delay,
                              max_reconnects=self.max_reconnects)
        if self.source_kind == "file":
            # realtime=True：按视频 fps 节拍喂帧。文件解码远快于实时，不节流
            # 会把宿主跑满（实测吃满约 7 个核），值守应等价于一路实时流。
            return FileSource(self.source_url, realtime=True)
        if self.source_kind == "camera":
            return VusCamera(self.source_url)
        raise ValueError("未知源类型: " + self.source_kind)

    def _stream_protocol(self):
        """判定本源的额外流协议；不适用返回 None。

        只在 source_kind=rtsp（网络流）时参与，避免把本地文件路径误判。
        """
        if self.source_kind != "rtsp":
            return None
        from .stream_protocols import detect_protocol
        protocol = detect_protocol(self.source_url)
        if protocol is None or protocol == "rtsp":
            return None
        return protocol

    def _build_stream_source(self, protocol):
        """按协议选后端：cv2 能直读的走 cv2，SRT 走 ffmpeg 管道。

        cv2 内置 FFmpeg 不带 libsrt（本轮实测），所以 SRT 必须用系统 ffmpeg。
        """
        from .stream_protocols import FFMPEG_PIPE_PROTOCOLS
        if protocol in FFMPEG_PIPE_PROTOCOLS:
            width, height = self._pipe_size()
            return FfmpegPipeSource(
                self.source_url, width=width, height=height,
                reconnect_delay=self.reconnect_delay,
                max_reconnects=self.max_reconnects,
                stop_event=self.stop_event)
        # 其余协议 cv2(FFMPEG) 可直读，复用既有回退源（带重连与节拍）。
        return _Cv2Source(self.source_url, self.reconnect_delay,
                          realtime=False, stop_event=self.stop_event)

    def _pipe_size(self):
        """ffmpeg 管道输出尺寸：给了就缩放，没给用保守默认并如实记录。

        rawvideo 必须定长读，尺寸不能猜；默认 640x360 与下游 L3 预算一致。
        """
        width = int(getattr(self, "pipe_width", 0) or 640)
        height = int(getattr(self, "pipe_height", 0) or 360)
        return width, height
    def open(self) -> bool:
        self._src = self._build()
        self._mono_anchor = None
        self._wall_anchor = None
        self.eof_reopens = 0
        self._last_read_clock = None
        self._needs_reanchor = False
        ok = self._src.open()
        self.ok = bool(ok)
        return self.ok

    def _reopen_after_eof(self) -> bool:
        """文件源片尾重开（回到首帧）；失败返回 False，由调用方计入读失败。"""
        src = self._src
        if src is None:
            return False
        try:
            src.close()
        except Exception:
            pass
        try:
            ok = bool(src.open())
        except Exception:
            return False
        if ok:
            self.eof_reopens += 1
        return ok

    def read(self):
        """返回 (ok, frame_bgr, ts)；断流/失败时计一次失败并返回 (False, None, None)。

        vus 源的单调时间戳经锚点映射为墙钟序列；重连或时钟偏差超过两秒
        时重新锚定。溯源仍是 host_receive——主机读帧时刻不冒充采集时刻。

        文件源是**有限回放**语义：片尾即读失败。值守不能因片尾结束，因此这里
        重开一次源并补读（回到首帧）；重开也失败才按读失败上报。
        """
        if self.stop_event is not None and self.stop_event.is_set():
            return False, None, None
        wall, mono = time.time(), time.monotonic()
        previous = self._last_read_clock
        self._last_read_clock = (wall, mono)
        if self.source_kind != 'file' and previous and (
                abs((wall-previous[0])-(mono-previous[1])) > 2
                or mono-previous[1] > 120):
            self._src.close()
            self._needs_reanchor = True
            if not self._src.open():
                self.ok = False
                return False, None, None
        ok, frame, ts = self._src.read()
        if not ok and self.source_kind == "file":
            if self._reopen_after_eof():
                ok, frame, ts = self._src.read()
        if not ok:
            self.read_failures += 1
            self._needs_reanchor = True
            self.ok = False
            return False, None, None
        self.ok = True
        if self.source_kind == "file":
            # 监视模式（循环回放当一路实时流）：事件时间取主机接收时刻。
            self.last_media_offset = (float(ts) if isinstance(
                ts, (int, float)) else None)
            return True, frame, time.time()
        if self._vus_monotonic and isinstance(ts, (int, float)):
            stats = getattr(self._src, 'stats', {})
            reconnects = stats.get('reconnects') if isinstance(stats, dict) else None
            if reconnects != self._source_reconnects:
                self._needs_reanchor = True
                self._source_reconnects = reconnects
            if (self._mono_anchor is not None and self._wall_anchor is not None
                    and abs(self._wall_anchor + (ts-self._mono_anchor) - time.time()) > 2):
                # Also cover adapters that reconnect internally without counters.
                self._needs_reanchor = True
            if self._needs_reanchor:
                self._mono_anchor = float(ts)
                self._wall_anchor = time.time()
                self._needs_reanchor = False
            elif self._mono_anchor is None:
                self._mono_anchor = time.monotonic()
                self._wall_anchor = time.time()
            ts = self._wall_anchor + (ts - self._mono_anchor)
        return True, frame, ts

    def close(self):
        if self._src is not None:
            try:
                self._src.close()
            except Exception:
                pass
        self._src = None
        self.ok = False

    def _safe_child_stats(self):
        """子源的 stats **脱敏后再透出**：vus 会把完整 source 回显进来，
        里面可能是带凭据的 URL 或本机绝对路径，不能直接进诊断面/日志。
        """
        raw = getattr(self._src, "stats", None)
        if not isinstance(raw, dict):
            return {}
        safe = dict(raw)
        if "source" in safe:
            from .stream_protocols import redact_source
            value = safe.get("source")
            text = str(value or "")
            # vus 的 source 形如 "rtsp:<url>"，先剥前缀再脱敏
            prefix = ""
            if ":" in text and not text.startswith(("rtsp://", "rtmp://",
                                                 "http://", "https://",
                                                 "srt://")):
                head, _, rest = text.partition(":")
                if head in ("rtsp", "rtmp", "hls", "srt", "file"):
                    prefix, text = head + ":", rest
            safe["source"] = prefix + redact_source(text)
        return safe

    @property
    def stats(self):
        if not self._src:
            return {"timestamp_kind": "unknown"}
        # 走脱敏副本：子源 stats 里的 `source` 可能是带凭据的 URL 或绝对路径，
        # 直接透出会让诊断面/日志泄露（上一轮遗留缺口）。
        stats = self._safe_child_stats()
        # VUS adapters may explicitly attest source_capture. An adapter that
        # does not declare provenance gets host_receive: vus 时间戳全部为
        # 主机单调时钟读帧时刻（本类已锚定转换回墙钟），绝不冒充采集时间。
        if self._vus_monotonic:
            stats.setdefault("timestamp_kind", "host_receive")
        else:
            stats.setdefault("timestamp_kind", "unknown")
        # 文件源片尾回绕次数（值守不因片尾结束的确定性证据）
        stats["eof_reopens"] = self.eof_reopens
        return stats


class MediaFileSource:
    """文件分析源：尽快顺序读完一遍，时间戳是媒体偏移（秒）。

    与 CameraSource 的文件监视不同：不按 fps 节流、片尾不回绕；读完置
    exhausted=True，由分析运行据此收尾。优先用 vus FileSource（时间戳 =
    帧号/fps），vus 缺席时用 cv2 并按 CAP_PROP_POS_MSEC 取偏移。
    """

    def __init__(self, path):
        self.path = str(path)
        self._src = None
        self._cap = None
        self.exhausted = False
        self.frames = 0
        self.fps = 0.0
        self.total_frames = 0

    def open(self):
        self.exhausted = False
        self.frames = 0
        try:
            from vus.source import FileSource
        except ImportError:
            FileSource = None
        if FileSource is not None:
            self._src = FileSource(self.path, realtime=False)
            if not self._src.open():
                self._src = None
                return False
            self.fps = float(getattr(self._src, "fps", 0.0) or 0.0)
            self.total_frames = int(getattr(self._src, "total_frames", 0) or 0)
            return True
        import cv2
        self._cap = cv2.VideoCapture(self.path)
        if not self._cap.isOpened():
            self._cap.release()
            self._cap = None
            return False
        self.fps = float(self._cap.get(cv2.CAP_PROP_FPS) or 0.0)
        self.total_frames = int(self._cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        return True

    def read(self):
        if self.exhausted:
            return False, None, None
        if self._src is not None:
            ok, frame, ts = self._src.read()
        elif self._cap is not None:
            import cv2
            ok, frame = self._cap.read()
            ts = None
            if ok:
                ts = (self.frames / self.fps if self.fps > 0
                      else float(self._cap.get(cv2.CAP_PROP_POS_MSEC)) / 1000.0)
        else:
            return False, None, None
        if not ok or frame is None:
            self.exhausted = True
            return False, None, None
        self.frames += 1
        return True, frame, max(0.0, float(ts or 0.0))

    def close(self):
        if self._src is not None:
            try:
                self._src.close()
            except Exception:
                pass
        if self._cap is not None:
            self._cap.release()
        self._src = None
        self._cap = None

    @property
    def stats(self):
        return {"frames": self.frames, "fps": self.fps,
                "total_frames": self.total_frames,
                "exhausted": self.exhausted,
                "timestamp_kind": "media_offset"}