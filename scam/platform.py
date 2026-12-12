"""platform.py —— 运行环境适配层。

当前产品目标平台是 Linux；历史多平台适配面已收敛：
- 控制台编码：Linux 终端默认 UTF-8，无需修复（入口兼容保留空实现）
- 信号处理：直接使用 SIGTERM/SIGHUP
- 浏览器打开：webbrowser 模块
- 路径：全部 os.path（本仓已遵守）
"""

import os
import webbrowser


def fix_console_encoding():
    """控制台编码兼容入口：Linux 终端默认 UTF-8，无需处理。

    保留空实现以维持入口与测试的调用合同不变。
    """
    return None


def safe_print(*args, **kwargs):
    """编码安全的 print（终端编码异常时降级为 ASCII 替换输出）。"""
    try:
        print(*args, **kwargs)
    except UnicodeEncodeError:
        safe_args = tuple(
            str(a).encode("ascii", errors="replace").decode("ascii")
            for a in args
        )
        print(*safe_args, **kwargs)


def open_browser(url):
    """打开浏览器。"""
    if os.environ.get("SCAM_NO_BROWSER"):
        return
    webbrowser.open(url)


def find_ffmpeg():
    """查找 ffmpeg 可执行文件路径；找不到返回 None。"""
    import shutil
    path = shutil.which("ffmpeg")
    return path


def app_data_dir(app_name="semantic-camera"):
    """获取应用数据目录。

    Linux 遵循 XDG 惯例：``~/.local/share/<app_name>``（HOME 决定）。
    产品默认链（linux_nvr → nvr_runtime → server）不经过本函数；
    数据落点由 systemd WorkingDirectory 下的相对路径控制。
    """
    return os.path.join(os.path.expanduser("~"), ".local", "share", app_name)


def default_data_root():
    """数据根目录默认值：保持相对 cwd（systemd WorkingDirectory 控制落点）。"""
    return "."


#: 数据目录或录像目录路径超过 150 字符时给出提示。
LONG_PATH_WARN_THRESHOLD = 150


def strip_long_path_prefix(path):
    """剥离扩展长路径前缀，返回普通路径字符串。"""
    raw = os.fspath(path)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    raw = str(raw)
    if raw.startswith("\\\\?\\UNC\\"):
        return "\\\\" + raw[8:]
    if raw.startswith("\\\\?\\"):
        return raw[4:]
    return raw


def to_long_path(path):
    """统一转换为规范化绝对路径。"""
    raw = strip_long_path_prefix(path)
    return os.path.abspath(raw)


def write_bytes_atomic(path, data, *, exclusive=False):
    """统一文件写入辅助函数：规范化绝对路径与原子落盘。"""
    import uuid
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError("write_bytes_atomic 需要 bytes 或 bytearray")
    content = bytes(data)
    clean_target = os.path.abspath(strip_long_path_prefix(path))
    long_target = to_long_path(clean_target)
    long_dir = to_long_path(os.path.dirname(clean_target))
    os.makedirs(long_dir, exist_ok=True)
    if exclusive:
        fd = None
        created = False
        created_identity = None
        try:
            fd = os.open(long_target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            opened = os.fstat(fd)
            created_identity = (opened.st_dev, opened.st_ino)
            with os.fdopen(fd, "wb") as stream:
                fd = None
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        except Exception:
            if fd is not None:
                os.close(fd)
            try:
                if created and created_identity is not None:
                    current = os.lstat(long_target)
                    if (current.st_dev, current.st_ino) == created_identity:
                        os.unlink(long_target)
            except OSError:
                pass
            raise
        return clean_target

    temp_name = ".w-%s.tmp" % (uuid.uuid4().hex[:12],)
    long_temp = os.path.join(long_dir, temp_name)
    try:
        with open(long_temp, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(long_temp, long_target)
    finally:
        try:
            if os.path.exists(long_temp):
                os.remove(long_temp)
        except OSError:
            pass
    return clean_target


def write_text_atomic(path, text, *, encoding="utf-8", exclusive=False):
    """统一文本文件原子写入辅助函数（内部走 `write_bytes_atomic`）。"""
    return write_bytes_atomic(
        path, str(text).encode(encoding), exclusive=exclusive
    )


def open_file(path, mode='r', **kwargs):
    """Normalized-absolute-path stream access for append-only logs and journals."""
    from pathlib import Path
    target = to_long_path(path)
    if any(flag in mode for flag in 'wax+'):
        os.makedirs(os.path.dirname(target), exist_ok=True)
    return Path(target).open(mode, **kwargs)


def check_path_length_warning(path, label="数据目录"):
    """检查目录路径长度是否超过 150 字符；超过时返回提示文案，否则返回 None。"""
    if not path:
        return None
    clean = os.path.abspath(strip_long_path_prefix(path))
    length = len(clean)
    if length > LONG_PATH_WARN_THRESHOLD:
        return (
            f"{label}路径超过 {LONG_PATH_WARN_THRESHOLD} 字符（当前 {length} 字符），"
            "建议迁移至更短路径以避免深层文件触及系统路径长度限制"
        )
    return None


def collect_path_length_warnings(*, data_dir=None, recording_root=None):
    """汇总数据目录与录像目录的 >150 字符路径提示。"""
    warnings = []
    w_data = check_path_length_warning(data_dir, "数据目录")
    if w_data:
        warnings.append(w_data)
    w_rec = check_path_length_warning(recording_root, "录像目录")
    if w_rec:
        warnings.append(w_rec)
    return warnings


def open_in_file_manager(path):
    """在系统文件管理器里打开目录（仅在存在图形会话且本机有 xdg-open 时调用）。

    打开器接受启动请求即返回 ok=True，不等待也不验证窗口是否实际弹出；
    缺少图形会话、缺少 xdg-open 或启动抛错时如实返回原因。
    """
    import shutil
    import subprocess

    if not (os.environ.get("DISPLAY") or "").strip() and not (
        os.environ.get("WAYLAND_DISPLAY") or ""
    ).strip():
        return {"ok": False, "reason": "no_display"}
    if shutil.which("xdg-open") is None:
        return {"ok": False, "reason": "opener_missing"}
    try:
        subprocess.Popen(["xdg-open", str(path)], start_new_session=True)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"opener_failed:{type(exc).__name__}"}
    return {"ok": True, "opener": "xdg-open"}
