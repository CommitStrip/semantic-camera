"""Disk watermarks and a background storage snapshot for the Win11 runtime."""
import os
import shutil
import threading
import time


def disk_usage(path):
    path = os.path.abspath(path)
    while not os.path.exists(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return shutil.disk_usage(path)


def low_space(usage):
    return usage.free < 5 * 1024**3 or usage.free < usage.total * .05


def default_cap_gb(path):
    return disk_usage(path).total * .2 / 1024**3


class StorageUsageCache:
    def __init__(self, root):
        self.root = root
        self._lock = threading.Lock()
        self._value = {'path': root, 'used': None, 'free': None,
                       'writable': None, 'reason': 'pending', 'sampled_at': None}

    def snapshot(self):
        with self._lock:
            return dict(self._value)

    def refresh(self):
        value = {'path': self.root, 'used': 0, 'free': None,
                 'writable': os.access(self.root, os.W_OK), 'sampled_at': time.time()}
        try:
            for base, dirs, names in os.walk(self.root, followlinks=False):
                dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(base, d))]
                for name in names:
                    try:
                        value['used'] += os.path.getsize(os.path.join(base, name))
                    except OSError:
                        pass
            usage = disk_usage(self.root)
            value.update(free=usage.free, total=usage.total)
        except OSError:
            value['reason'] = 'storage_unavailable'
        with self._lock:
            self._value = value

    def run(self, stop_event, interval=60):
        while not stop_event.is_set():
            self.refresh()
            if stop_event.wait(interval):
                break
