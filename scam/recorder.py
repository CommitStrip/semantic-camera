"""recorder.py —— 录像分段（ffmpeg 子进程流拷贝，零 CPU）+ 保留策略。"""

import os
import queue
import re
import subprocess
import threading
import time

_SEG_RE = re.compile(
    r"seg_(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})\.mp4$")


def seg_start_time(path):
    """按本地时区解析分段文件名的起始时间戳；非分段名返回 None。"""
    match = _SEG_RE.search(str(path).replace("\\", "/"))
    if not match:
        return None
    y, mo, d, h, mi, s = (int(g) for g in match.groups())
    return time.mktime((y, mo, d, h, mi, s, 0, 0, -1))


_DAY_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def valid_day_segments(root):
    """目录围栏（Z4.2）：只枚举 root 下**单层有效 YYYY-MM-DD 目录**中、
    目录日期与分段文件名日期一致的 seg_*.mp4。

    任意子目录（如 not-a-date/）、目录日≠文件名日的分段一律排除——
    保留策略与活动段判定共用本围栏，绝不按裸 glob 清理。
    """
    import glob
    root = str(root)
    if not os.path.isdir(root):
        return []
    hits = []
    try:
        entries = os.listdir(root)
    except OSError:
        return []
    for day_dir in entries:
        if not _DAY_DIR_RE.match(day_dir):
            continue
        try:
            dir_date = time.strptime(day_dir, "%Y-%m-%d")
        except ValueError:
            continue
        for fp in glob.glob(os.path.join(root, day_dir, "seg_*.mp4")):
            t = seg_start_time(fp)
            if t is None:
                continue
            file_date = time.localtime(t)
            if (file_date.tm_year, file_date.tm_mon, file_date.tm_mday) == \
                    (dir_date.tm_year, dir_date.tm_mon, dir_date.tm_mday):
                hits.append(fp)
    return hits


def device_name_for_index(index):
    """把 OpenCV 的摄像头索引（"0"）换成 dshow 能接受的人读设备名。

    配置里存的是索引，因为 OpenCV 用索引打开设备；但 ffmpeg 的 dshow
    输入要名字（"Integrated Camera"）。两者之间只能按枚举顺序对应：
    用 ffmpeg 自带的设备枚举列出全部视频设备，取第 N 个。

    枚举失败返回 None（没装 ffmpeg、设备名为空等），由调用方如实报错，
    不在这里编造一个名字让 ffmpeg 去猜。
    """
    text = str(index or "").strip()
    if not text.isdigit():
        return None
    position = int(text)
    from .platform import find_ffmpeg
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return None
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-list_devices", "true",
             "-f", "dshow", "-i", "dummy"],
            capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    # 设备清单打在 stderr，形如：
    #   [dshow @ ...] DirectShow video devices (some may be both video and audio)
    #   [dshow @ ...]  "Integrated Camera"
    names = []
    for line in proc.stderr.decode("utf-8", "replace").splitlines():
        # 实测 ffmpeg 9.x 的设备行形如：
        #   [in#0 @ ...] "Integrated Camera" (video)
        #   [in#0 @ ...]   Alternative name "@device_pnp_..."
        # 只认带 (video) 标注的行，并跳过 Alternative name——那是同一设备
        # 的第二个写法，当成新设备会让索引整体错位。
        if "Alternative name" in line:
            continue
        if "(video)" not in line:
            continue
        quoted = re.findall(r'"([^"]+)"', line)
        if quoted:
            names.append(quoted[0])
    if position < len(names):
        return names[position]
    return None


class SegmentRecorder:
    """每相机一个 ffmpeg 子进程，流拷贝分段录像（10 分钟/段）。

    零转码（-c copy），按日期目录落盘，保留策略双闸（天数+容量）。
    """

    def __init__(self, camera_id, rtsp_url, storage_root="storage/cameras",
                 segment_seconds=600, retention_days=7, cap_gb=None,
                 fragmented=False, source_kind="rtsp", fps=10.0):
        self.camera_id = camera_id
        self.rtsp_url = rtsp_url
        #: 来源形态：rtsp（网络流）/ file（本机视频文件）/ camera（本机摄像头设备）。
        #: 网络流/文件由 ffmpeg 直接拉流拷贝；本机摄像头因 OpenCV 独占设备，
        #: 改由值守线程把已读帧通过 pipe:0 喂给 ffmpeg 编码分段。
        self.source_kind = str(source_kind or "rtsp")
        self.storage_root = os.path.join(storage_root, camera_id)
        self.segment_seconds = segment_seconds
        self.retention_days = retention_days
        from .storage_safety import default_cap_gb
        self.cap_gb = default_cap_gb(self.storage_root) if cap_gb is None else cap_gb
        #: 分片 MP4：让仍在写入的分段也能被读取。
        #: 默认关闭以保持既有产物的格式行为；需要"边录边切"的调用方开启。
        self.fragmented = bool(fragmented)
        self.fps = max(1.0, float(fps or 10.0))
        self.proc = None
        self._day = None
        self._started_at = None
        self._last_clock = None
        self._pipe_armed = False
        self._pipe_lock = threading.Lock()
        self._pipe_queue = None
        self._pipe_thread = None
        self._pipe_size = None
        self._pipe_ffmpeg = None
        self._pipe_last_push = 0.0
        self._pipe_error = None

    def start(self, now=None):
        """启动 ffmpeg 分段录像；本机摄像头先就绪目录，首帧到达再拉起管道子进程。"""
        from .storage_safety import disk_usage, low_space
        if low_space(disk_usage(self.storage_root)):
            raise RuntimeError('low_disk_space: 录像已停止，磁盘空间不足')
        from .platform import find_ffmpeg
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise RuntimeError(
                "未找到 ffmpeg——请安装并加入 PATH（录像功能不可用）")
        now = time.time() if now is None else now
        desired_day = time.strftime("%Y-%m-%d", time.localtime(now))
        day_root = os.path.join(self.storage_root, desired_day)
        from .platform import to_long_path
        os.makedirs(to_long_path(day_root), exist_ok=True)
        if self.source_kind == "camera":
            if self._pipe_armed:
                return
            self._day = desired_day
            self._started_at = now
            self._pipe_ffmpeg = ffmpeg
            self._pipe_error = None
            self._pipe_armed = True
            return
        if self.running:
            return
        self._day = desired_day
        out_pattern = os.path.join(day_root, "seg_%Y%m%d-%H%M%S.mp4")
        from .process_job import spawn_managed
        self._started_at = now
        self.proc = spawn_managed(
            self.ffmpeg_args(ffmpeg, to_long_path(out_pattern)),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)

    def _pipe_args(self, ffmpeg, out_pattern, *, width=640, height=480, fps=None):
        """本机摄像头的管道喂帧参数（从 pipe:0 读取 raw bgr24 帧并分段编码）。"""
        rate = max(1.0, float(fps if fps is not None else self.fps))
        args = [
            ffmpeg,
            "-loglevel", "error",
            "-f", "rawvideo",
            "-pix_fmt", "bgr24",
            "-s", f"{int(width)}x{int(height)}",
            "-r", f"{rate:g}",
            "-use_wallclock_as_timestamps", "1",
            "-i", "pipe:0",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-tune", "zerolatency",
            "-pix_fmt", "yuv420p",
            "-g", str(max(15, int(round(rate * 2)))),
            "-f", "segment",
            "-segment_time", str(self.segment_seconds),
            "-reset_timestamps", "1",
            "-strftime", "1",
        ]
        if self.fragmented:
            args += ["-segment_format_options",
                     "movflags=+frag_keyframe+empty_moov+default_base_moof"]
        args.append(out_pattern)
        return args

    def ffmpeg_args(self, ffmpeg, out_pattern, *, width=640, height=480, fps=None):
        """分段录制的 ffmpeg 参数；单独抽出来便于核对与测试。"""
        if self.source_kind == "camera":
            return self._pipe_args(
                ffmpeg, out_pattern, width=width, height=height, fps=fps)
        args = [ffmpeg,
                "-loglevel", "error",
                *(["-rtsp_transport", "tcp", "-timeout", "10000000"]
                  if self.rtsp_url.lower().startswith("rtsp://") else []),
                "-i", self.rtsp_url,
                "-c", "copy",                # 流拷贝零 CPU
                "-f", "segment",
                "-segment_time", str(self.segment_seconds),
                "-reset_timestamps", "1",
                "-strftime", "1"]
        if self.fragmented:
            # 普通 MP4 把索引写在文件尾，录制中的文件无法读取
            # （ffprobe 报 moov atom not found）。事件切片必须读"仍在写"
            # 的那一段，因此改用分片 MP4：边录边可读。
            args += ["-segment_format_options",
                     "movflags=+frag_keyframe+empty_moov+default_base_moof"]
        args.append(out_pattern)
        return args

    @staticmethod
    def _coerce_bgr_frame(frame):
        import numpy as np
        arr = np.asarray(frame)
        if arr.ndim == 2:
            arr = np.repeat(arr[:, :, None], 3, axis=2)
        elif arr.ndim == 3 and arr.shape[2] == 1:
            arr = np.repeat(arr, 3, axis=2)
        elif arr.ndim != 3 or arr.shape[2] < 3:
            return None
        if arr.shape[2] > 3:
            arr = arr[:, :, :3]
        if arr.dtype != np.uint8:
            arr = np.clip(arr, 0, 255).astype(np.uint8)
        h, w = int(arr.shape[0]), int(arr.shape[1])
        if h <= 0 or w <= 0:
            return None
        return np.ascontiguousarray(arr), w, h

    def _pipe_writer_loop(self, proc, q):
        try:
            while True:
                item = q.get()
                if item is None:
                    break
                stdin = proc.stdin
                if stdin is None:
                    break
                stdin.write(item)
        except (BrokenPipeError, OSError, ValueError) as exc:
            self._pipe_error = str(exc) or type(exc).__name__
        finally:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass

    def _detach_pipe(self):
        with self._pipe_lock:
            proc = self.proc
            q = self._pipe_queue
            thread = self._pipe_thread
            self.proc = None
            self._pipe_queue = None
            self._pipe_thread = None
            self._pipe_size = None
        if q is not None:
            deadline = time.monotonic() + 2.0
            enqueued = False
            while thread is not None and thread.is_alive() and time.monotonic() < deadline:
                try:
                    q.put(None, timeout=0.05)
                    enqueued = True
                    break
                except queue.Full:
                    continue
            if not enqueued:
                while True:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        break
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)

    def push_frame(self, frame, observed_at=None, *, force=False):
        """接收值守采集帧并写入 ffmpeg stdin 管道（非阻塞，队列满时丢弃最旧帧）。"""
        if self.source_kind != "camera" or not self._pipe_armed or frame is None:
            return False
        now_mono = time.monotonic()
        if not force and self._pipe_last_push > 0 and (
                now_mono - self._pipe_last_push) < (0.8 / self.fps):
            return False
        coerced = self._coerce_bgr_frame(frame)
        if coerced is None:
            return False
        bgr, width, height = coerced
        now = time.time() if observed_at is None else float(observed_at)
        desired_day = time.strftime("%Y-%m-%d", time.localtime(now))

        need_restart = False
        with self._pipe_lock:
            if not self._pipe_armed:
                return False
            if (self.proc is None or self.proc.poll() is not None
                    or self._pipe_size != (width, height)
                    or self._day != desired_day):
                need_restart = True

        if need_restart:
            self._detach_pipe()
            from .platform import find_ffmpeg, to_long_path
            from .process_job import spawn_managed
            ffmpeg = self._pipe_ffmpeg or find_ffmpeg()
            if not ffmpeg:
                return False
            day_root = os.path.join(self.storage_root, desired_day)
            os.makedirs(to_long_path(day_root), exist_ok=True)
            out_pattern = os.path.join(day_root, "seg_%Y%m%d-%H%M%S.mp4")
            args = self._pipe_args(
                ffmpeg, to_long_path(out_pattern), width=width, height=height)
            with self._pipe_lock:
                if not self._pipe_armed:
                    return False
                proc = spawn_managed(
                    args,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL)
                q = queue.Queue(maxsize=4)
                thread = threading.Thread(
                    target=self._pipe_writer_loop,
                    args=(proc, q),
                    name=f"rec-pipe-{self.camera_id}",
                    daemon=True,
                )
                self.proc = proc
                self._pipe_queue = q
                self._pipe_thread = thread
                self._pipe_size = (width, height)
                self._day = desired_day
                self._started_at = now
                self._pipe_error = None
                thread.start()

        with self._pipe_lock:
            q = self._pipe_queue
            proc = self.proc
            if q is None or proc is None or proc.poll() is not None:
                return False
            raw = bgr.tobytes()
            if q.full():
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
            try:
                q.put_nowait(raw)
            except queue.Full:
                return False
            self._pipe_last_push = time.monotonic()
            return True

    def stop(self):
        if self.source_kind == "camera":
            with self._pipe_lock:
                self._pipe_armed = False
            self._detach_pipe()
            return
        if self.proc:
            try:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
            finally:
                self.proc = None

    def maintain(self, now=None):
        """进程退出或跨日时重启；新日期目录在启动前明确创建。"""
        now = time.time() if now is None else now
        desired_day = time.strftime("%Y-%m-%d", time.localtime(now))
        if self.source_kind == "camera":
            if self.proc is not None and self.proc.poll() is not None:
                self._detach_pipe()
            age = self._segment_age(now)
            mono = time.monotonic()
            previous = self._last_clock
            self._last_clock = (now, mono)
            clock_jump = previous is not None and (
                abs((now - previous[0]) - (mono - previous[1])) > 2
                or mono - previous[1] > 120)
            if (self._pipe_armed and self._day == desired_day
                    and not clock_jump
                    and (self.proc is None
                         or age is None
                         or age <= 2 * self.segment_seconds)):
                return False
            self._detach_pipe()
            with self._pipe_lock:
                self._pipe_armed = False
            self.start(now=now)
            return True
        if self.proc is not None and not self.running:
            self.proc = None
        age = self._segment_age(now)
        mono = time.monotonic()
        previous = self._last_clock
        self._last_clock = (now, mono)
        clock_jump = previous is not None and (
            abs((now-previous[0])-(mono-previous[1])) > 2
            or mono-previous[1] > 120)
        if (self.running and self._day == desired_day
                and not clock_jump
                and (age is None or age <= 2 * self.segment_seconds)):
            return False
        if self.running:
            self.stop()
        self.start(now=now)
        return True

    def _segment_age(self, now):
        path = self.current_segment
        try:
            modified = os.path.getmtime(path) if path else self._started_at
        except OSError:
            modified = self._started_at
        if modified is None:
            return None
        return max(0.0, now - max(modified, self._started_at or modified))

    @property
    def last_segment_age_s(self):
        return self._segment_age(time.time())

    @property
    def running(self):
        if self.source_kind == "camera":
            return bool(self._pipe_armed and (
                self.proc is None or self.proc.poll() is None))
        return self.proc is not None and self.proc.poll() is None

    @property
    def current_segment(self):
        """ffmpeg 分段复用器当前正在写的分段：文件名时间最新的 seg_*.mp4。

        按文件名而非 mtime 判定——进程卡死不再滚动分段时，文件名最新者仍是
        当前段（mtime 会老化，不足以保护长卡死场景）。保留策略经由
        RecordingManager 把该文件列入显式豁免集合，构成强契约。
        目录围栏与保留策略共用 valid_day_segments。空返回 None。
        """
        best = None
        best_t = None
        for path in valid_day_segments(self.storage_root):
            t = seg_start_time(path)
            if t is not None and (best_t is None or t > best_t):
                best, best_t = path, t
        return best


class RetentionPolicy:
    """保留策略：按天数 + 按容量双闸清理旧分段。

    三层保护契约（Z4.1）：
    1. 只枚举 seg_*.mp4——clips/手工 mp4 结构性不可清理；
    2. 显式豁免集合 protected——Manager 传入每相机当前活动段（按文件名判定，
       不依赖 mtime，进程卡死 mtime 老化也绝不删除）；
    3. min_age_s 纵深防御——刚写完不久的分段一律跳过。
    clips 与数据库不在清理根（策略根=单相机分段目录）。
    """

    def __init__(self, storage_root, retention_days=7, cap_gb=None,
                 min_age_s=120):
        self.root = storage_root
        self.retention_days = retention_days
        self.cap_gb = cap_gb
        self.min_age_s = max(0, int(min_age_s))
        #: 最近一次 enforce 实际删除的分段（绝对路径）：调用方据此级联
        #: 删除引用这些分段的事件（统一保留口径）。
        self.removed_paths = []

    def _segments(self):
        """目录围栏枚举：仅单层有效日期目录、目录日=文件名日的 seg_*.mp4。"""
        return valid_day_segments(self.root)

    def enforce(self, protected=None, *, now=None, dry_run=False):
        """执行清理，返回删除的文件数（删除的路径见 removed_paths）。

        强契约三层：
        1. 只枚举 seg_*.mp4（clips/手工 mp4 结构性不可清理）；
        2. 显式豁免集合 protected（绝对路径；Manager 传入每相机当前活动段，
           按文件名判定、不依赖 mtime——进程卡死 mtime 老化也绝不删除）；
        3. min_age_s 纵深防御（过新段一律跳过）。

        确定性顺序：先年龄闸（mtime 升序，遇首个未过期即停），再容量闸
        （剩余分段最旧优先删到水位下）。单文件删除失败不中断本轮对其余
        分段的清理；存在失败时最后抛 RuntimeError，由调用方降级为该相机
        录像健康事件，绝不影响告警链。
        """
        removed = 0
        failures = 0
        self.removed_paths = []
        self.expired_paths = []
        self.capacity_paths = []
        now = time.time() if now is None else float(now)
        cutoff = now - self.retention_days * 86400
        protected_set = {
            os.path.normcase(os.path.abspath(p))
            for p in (protected or [])}

        def _skip(fp):
            if os.path.normcase(os.path.abspath(fp)) in protected_set:
                return True
            return now - os.path.getmtime(fp) < self.min_age_s

        for fp in sorted(self._segments(), key=os.path.getmtime):
            if not self.retention_days:
                break
            if os.path.getmtime(fp) >= cutoff:
                break
            if _skip(fp):
                continue
            try:
                if not dry_run:
                    os.remove(fp)
                removed += 1
                self.removed_paths.append(os.path.abspath(fp))
                self.expired_paths.append(os.path.abspath(fp))
            except OSError:
                failures += 1

        if self.cap_gb:
            cap_bytes = self.cap_gb * 1024 ** 3
            total = 0
            for fp in self._segments():
                if os.path.abspath(fp) in self.removed_paths:
                    continue
                try:
                    total += os.path.getsize(fp)
                except OSError:
                    continue
            if total > cap_bytes:
                for fp in sorted(self._segments(), key=os.path.getmtime):
                    if os.path.abspath(fp) in self.removed_paths:
                        continue
                    if total <= cap_bytes:
                        break
                    if _skip(fp):
                        continue
                    try:
                        size = os.path.getsize(fp)
                        if not dry_run:
                            os.remove(fp)
                        total -= size
                        removed += 1
                        self.removed_paths.append(os.path.abspath(fp))
                        self.capacity_paths.append(os.path.abspath(fp))
                    except OSError:
                        failures += 1
        if failures:
            raise RuntimeError(
                f"{failures} 个分段清理失败（磁盘/权限），本轮其余分段已处理")
        return removed


_CAMERA_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _safe_part(value, fallback="camera"):
    cleaned = _CAMERA_ID_RE.sub("-", str(value)).strip("-_")[:48]
    return cleaned or fallback


class RecordingManager:
    """每相机 0/1 个分段录像器的薄管理壳：启停、降级状态、健康快照。

    ffmpeg 缺失/启动失败只记降级原因，绝不抛出阻断值守。
    """

    def __init__(self, storage_root):
        self.storage_root = os.path.abspath(storage_root)
        self._recorders = {}
        self._policies = {}
        self._errors = {}

    def enable(self, camera_id, rtsp_url, **kwargs):
        camera_id = _safe_part(camera_id)
        if camera_id in self._recorders:
            return True
        try:
            recorder = SegmentRecorder(
                camera_id, rtsp_url, storage_root=self.storage_root, **kwargs)
            recorder.start()
        except Exception as e:
            self._errors[camera_id] = str(e)
            return False
        self._recorders[camera_id] = recorder
        self._policies[camera_id] = RetentionPolicy(
            recorder.storage_root,
            retention_days=recorder.retention_days,
            cap_gb=recorder.cap_gb,
            # 活动段保护窗口：覆盖一个完整段周期以上，正在写/刚写完的段绝不删
            min_age_s=max(120, 2 * recorder.segment_seconds))
        self._errors.pop(camera_id, None)
        return True

    def status(self):
        items = []
        for camera_id, recorder in self._recorders.items():
            items.append({"camera": camera_id,
                          "recording": recorder.running,
                          "last_segment_age_s": recorder.last_segment_age_s,
                          "error": self._errors.get(camera_id)})
        for camera_id, error in self._errors.items():
            if camera_id not in self._recorders:
                items.append({"camera": camera_id, "recording": False,
                              "error": error})
        return items

    def maintain(self, now=None):
        """维持录像进程、跨日轮转并执行容量双闸；故障只降级单相机。"""
        healthy = 0
        for camera_id, recorder in list(self._recorders.items()):
            try:
                recorder.maintain(now=now)
            except Exception as exc:
                self._errors[camera_id] = f"录像进程维护失败: {exc}"
                continue
            healthy += 1
            # 强契约：当前活动段（文件名最新 seg_*）显式豁免——不依赖 mtime，
            # 进程卡死 mtime 老化时容量闸也绝不能删正在写的分段。
            current = recorder.current_segment
            protected = {current} if current else None
            try:
                self._policies[camera_id].enforce(protected=protected)
            except Exception as exc:
                # 清理失败不能让告警链或录像进程停摆，但必须在健康接口可见。
                self._errors[camera_id] = f"录像保留清理失败: {exc}"
            else:
                self._errors.pop(camera_id, None)
        return healthy

    def stop_all(self):
        for recorder in self._recorders.values():
            try:
                recorder.stop()
            except Exception:
                pass
        self._recorders.clear()
        self._policies.clear()
