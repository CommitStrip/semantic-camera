"""Data-directory scoped instance ownership and bound endpoint publication."""
from contextvars import ContextVar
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
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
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


def entry_root(argv):
    args = list(sys.argv[1:] if argv is None else argv)
    for key in ('--db',):
        for i, arg in enumerate(args):
            value = (arg.split('=', 1)[1] if arg.startswith(key+'=') else
                     args[i+1] if arg == key and i+1 < len(args) else None)
            if value:
                parent = Path(value).resolve().parent
                return parent.parent if parent.name == 'storage' else parent
    # 无 --db 时实例根跟随工作目录（systemd WorkingDirectory）。
    return Path('.').resolve()


def single_instance(fn):
    """Linux 单实例由 systemd 保证：装饰器保持直通，不落实例锁文件。

    保留装饰器形态与 ``guarded`` 签名，维持既有入口装配与测试合同不变。
    """
    @wraps(fn)
    def guarded(argv=None, *args, **kwargs):
        return fn(argv, *args, **kwargs)
    return guarded


def bind_error_message(exc):
    code = getattr(exc, 'winerror', None) or getattr(exc, 'errno', None)
    if code == 10013:
        return '端口访问被系统拒绝，请检查端口保留或安全软件设置。'
    if code in (10048, 98):
        return '端口已被其他程序占用，请关闭占用程序或选择其他端口。'
    return '工作台端口无法绑定，请检查监听地址与系统网络设置。'


def bind_workbench(factory, state, *, root, host='127.0.0.1', port=8600, **kwargs):
    ports = range(8600, 8620) if port == 8600 else (port,)
    for candidate in ports:
        try:
            server = factory(state, host=host, port=candidate, **kwargs)
        except OSError as exc:
            if (getattr(exc, 'winerror', None) or exc.errno) not in (10013, 10048, 98):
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
