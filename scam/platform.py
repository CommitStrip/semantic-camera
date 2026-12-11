"""platform.py —— 平台适配层。

解决的平台差异：
- 控制台编码：Windows cmd 默认 GBK/CP936，中文/emoji 可能 UnicodeEncodeError
- 信号处理：Windows 无 SIGTERM/SIGHUP，用 threading.Event 替代
- 浏览器打开：webbrowser 模块跨平台
- 路径：全部 os.path（本仓已遵守）
"""

import os
import sys
import webbrowser


def is_windows():
    return sys.platform == "win32"


def is_macos():
    return sys.platform == "darwin"


def fix_console_encoding():
    """Windows 控制台编码修复：确保 UTF-8 输出不崩。"""
    if is_windows():
        os.environ.setdefault("PYTHONIOENCODING", "utf-8")
        # Python 3.15 前 Windows 控制台默认非 UTF-8
        if hasattr(sys.stdout, "reconfigure"):
            try:
                sys.stdout.reconfigure(encoding="utf-8", errors="replace")
                sys.stderr.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def safe_print(*args, **kwargs):
    """编码安全的 print（Windows GBK 控制台不会因 emoji/中文崩）。"""
    try:
        print(*args, **kwargs)
    except UnicodeEncodeError:
        safe_args = tuple(
            str(a).encode("ascii", errors="replace").decode("ascii")
            for a in args
        )
        print(*safe_args, **kwargs)


def open_browser(url):
    """跨平台打开浏览器。"""
    if os.environ.get("SCAM_NO_BROWSER"):
        return
    webbrowser.open(url)


def find_ffmpeg():
    """查找 ffmpeg 可执行文件路径；找不到返回 None。"""
    import shutil
    from pathlib import Path
    base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent / "_internal"))
    exe_names = ("ffmpeg.exe", "ffmpeg") if is_windows() else ("ffmpeg", "ffmpeg.exe")
    for exe_name in exe_names:
        bundled = base / "bin" / exe_name
        if bundled.is_file():
            return str(bundled)
    if is_macos():
        # .app bundle 里 ffmpeg 可能在 Contents/Resources/bin/ffmpeg 或 Contents/MacOS/bin/ffmpeg
        exe_dir = Path(sys.executable).resolve().parent
        for candidate in (
            exe_dir / "bin" / "ffmpeg",
            exe_dir.parent / "Resources" / "bin" / "ffmpeg",
        ):
            if candidate.is_file():
                return str(candidate)
    path = shutil.which("ffmpeg")
    if path:
        return path
    if is_macos():
        # macOS GUI .app 默认 PATH 不包含 Homebrew 路径
        for candidate in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def app_data_dir(app_name="semantic-camera"):
    """获取应用数据目录（跨平台）。

    显式设置 `LOCALAPPDATA` 时优先采用（便于测试注入与受控部署）；
    否则 Windows 用 %LOCALAPPDATA%，macOS 用 ~/Library/Application Support，
    其他平台用 XDG 风格路径。
    """
    override = os.environ.get("LOCALAPPDATA")
    if override:
        return os.path.join(override, app_name)
    if is_windows():
        base = os.path.expanduser("~")
        return os.path.join(base, "AppData", "Local", app_name)
    if is_macos():
        return os.path.join(
            os.path.expanduser("~"), "Library", "Application Support", app_name
        )
    return os.path.join(os.path.expanduser("~"), ".local", "share", app_name)


def default_data_root():
    """数据根目录默认值：Windows/macOS 用应用数据目录（应用包/仓库目录可能不可写）；
    其他平台保持相对 cwd。"""
    if is_windows() or is_macos():
        return app_data_dir()
    return "."


#: 数据目录或录像目录路径超过 150 字符时给出提示。
LONG_PATH_WARN_THRESHOLD = 150


def strip_long_path_prefix(path):
    """剥离 Windows `\\\\?\\` 扩展长路径前缀，返回普通绝对路径。"""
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
    """Windows 下统一转换为 `\\\\?\\` 长路径前缀格式，避免 260 字符 MAX_PATH 失败。"""
    raw = strip_long_path_prefix(path)
    norm = os.path.abspath(raw)
    if not is_windows():
        return norm
    if norm.startswith("\\\\?\\"):
        return norm
    if norm.startswith("\\\\"):
        return "\\\\?\\UNC\\" + norm[2:]
    return "\\\\?\\" + norm


def write_bytes_atomic(path, data, *, exclusive=False):
    """统一文件写入辅助函数：自动处理 Windows `\\\\?\\` 长路径前缀与原子落盘。"""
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
    """统一文本文件原子写入辅助函数（内部走 `write_bytes_atomic` 长路径处理）。"""
    return write_bytes_atomic(
        path, str(text).encode(encoding), exclusive=exclusive
    )


def open_file(path, mode='r', **kwargs):
    """Long-path aware stream access for append-only logs and journals."""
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
