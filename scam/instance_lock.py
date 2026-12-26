"""Data-directory scoped instance ownership and bound endpoint publication."""
from contextvars import ContextVar
import errno
from functools import wraps
import json
import os
from pathlib import Path
import sys
import threading

_active = ContextVar('scam_instance_root', default=None)


class InstanceLock:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.handle = None
        #: 上一次 acquire 失败的具体原因（供调用方如实报出，不是猜测）
        self.error = None

    def acquire(self):
        from .platform import to_long_path
        path = self.root / 'storage' / '.instance.lock'
        os.makedirs(to_long_path(path.parent), exist_ok=True)
        handle = open(to_long_path(path), 'a+b')
        try:
            if path.stat().st_size == 0:
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            if sys.platform == 'win32':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            # 锁拿不到时把**真实原因**带出去：只写"无法取得数据目录锁"
            # 会把权限不足、磁盘只读、路径过长等完全不同的故障糊成一句，
            # 现场只能靠猜。异常类型和 errno 足够定位方向，又不含路径与凭据。
            handle.close()
            self.error = "%s:errno=%s" % (
                type(exc).__name__, getattr(exc, "errno", "?"))
            return False
        self.handle = handle
        return True

    def close(self):
        if self.handle is not None:
            self.handle.close()
            self.handle = None

    def __enter__(self):
        if not self.acquire():
            raise OSError('已有实例运行')
        return self

    def __exit__(self, *args):
        self.close()


def running_address(root):
    try:
        data = json.loads((Path(root)/'storage/runtime.json').read_text(encoding='utf-8'))
        host, port = data['host'], int(data['port'])
        if host == '127.0.0.1' and 0 < port < 65536:
            return f'http://{host}:{port}'
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return '工作台地址暂不可用（实例正在启动）'


def write_runtime(root, host, port):
    path = Path(root)/'storage/runtime.json'
    from .platform import write_text_atomic
    write_text_atomic(path, json.dumps({'pid': os.getpid(), 'host': host, 'port': port}))




class DuplicatePathArg(ValueError):
    """同一路径参数被指定了多次（含 --x 值 / --x=值 混用）。"""

    def __init__(self, name, values):
        self.name = name
        self.values = list(values)
        super().__init__(
            "%s 被指定了 %d 次：%s" % (name, len(self.values),
                                    " / ".join(self.values)))


def path_args(argv, name):
    """收集某个路径参数的全部取值（含 --x 值 与 --x=值 两种写法）。

    第 47 轮：实例锁取第一个 --db，argparse 取最后一个。同一条命令出现两个
    不同目录的 --db 时，进程会锁住 A 却在 B 的事件库上运行；--config 同理，
    向导可能改档案 A 而运行时按档案 B 值守。这里统一取值，由调用方决定
    拒绝还是接受，保证锁、向导、运行时看到同一份结果。
    """
    values = []
    args = list(sys.argv[1:] if argv is None else argv)
    index = 0
    while index < len(args):
        arg = args[index]
        if arg.startswith(name + "="):
            values.append(arg.split("=", 1)[1])
        elif arg == name:
            if index + 1 < len(args):
                values.append(args[index + 1])
                index += 1
        index += 1
    return values


def single_path_arg(argv, name, default=None):
    """取该参数的唯一值；出现多个不同取值时抛 DuplicatePathArg。

    重复但取值相同（同一路径写两遍）不视为冲突——那不是歧义，只是冗余。
    """
    values = path_args(argv, name)
    if not values:
        return default
    unique = []
    for value in values:
        if value not in unique:
            unique.append(value)
    if len(unique) > 1:
        raise DuplicatePathArg(name, unique)
    return unique[0]

def entry_root(argv):
    from .platform import app_data_dir
    # 第 47 轮：与运行时、向导共用同一份解析；重复且互相矛盾时抛
    # DuplicatePathArg，绝不在 A 目录加锁、却跑在 B 目录的库上。
    value = single_path_arg(argv, '--db')
    if value:
        parent = Path(value).resolve().parent
        return parent.parent if parent.name == 'storage' else parent
    return Path(app_data_dir()).resolve()


def single_instance(fn):
    @wraps(fn)
    def guarded(argv=None, *args, **kwargs):
        tokens = list(sys.argv[1:] if argv is None else argv)
        if (sys.platform not in ('win32', 'darwin') or '--help' in tokens or '-h' in tokens
                or _active.get() is not None):
            return fn(argv, *args, **kwargs)
        try:
            root = entry_root(tokens)
            # 配置档案也在这里统一校验：向导与运行时必须看同一份。
            single_path_arg(tokens, '--config')
        except DuplicatePathArg as exc:
            from .platform import safe_print
            safe_print('拒绝启动：' + str(exc))
            safe_print('同一路径参数只能指定一次；请只保留一个取值后重试。')
            return 5
        lock = InstanceLock(root)
        try:
            acquired = lock.acquire()
        except OSError:
            acquired = False
        if not acquired:
            from .platform import safe_print
            safe_print('已有实例运行或无法取得数据目录锁：' + running_address(root))
            if getattr(lock, 'error', None):
                safe_print('原因：' + str(lock.error))
            safe_print('若没有其他实例，请检查数据目录是否可写以及当前用户的访问权限。')
            return 3
        token = _active.set(root)
        try:
            from .process_job import cleanup_orphan_ffmpeg
            cleanup_orphan_ffmpeg(root)
            return fn(argv, *args, **kwargs)
        finally:
            _active.reset(token)
            lock.close()
    return guarded


_BIND_DENIED_CODES = {10013, errno.EACCES}
_BIND_IN_USE_CODES = {10048, 98, errno.EADDRINUSE}
_BIND_RETRY_CODES = _BIND_DENIED_CODES | _BIND_IN_USE_CODES


def bind_error_message(exc):
    code = getattr(exc, 'winerror', None) or getattr(exc, 'errno', None)
    if code in _BIND_DENIED_CODES:
        return '端口访问被系统拒绝，请检查端口保留或安全软件设置。'
    if code in _BIND_IN_USE_CODES:
        return '端口已被其他程序占用，请关闭占用程序或选择其他端口。'
    return '工作台端口无法绑定，请检查监听地址与系统网络设置。'


def bind_workbench(factory, state, *, root, host='127.0.0.1', port=8600, **kwargs):
    ports = range(8600, 8620) if port == 8600 else (port,)
    for candidate in ports:
        try:
            server = factory(state, host=host, port=candidate, **kwargs)
        except OSError as exc:
            if (getattr(exc, 'winerror', None) or exc.errno) not in _BIND_RETRY_CODES:
                raise
            if candidate == ports[-1]:
                raise OSError(bind_error_message(exc)) from None
            continue
        try:
            write_runtime(root, host, server.server_port)
        except OSError:
            server.server_close()
            raise
        return server
