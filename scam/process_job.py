"""Keep spawned subprocesses in a Windows kill-on-close job."""
import os
from pathlib import Path
import subprocess
import sys
import threading

_job = None
_lock = threading.Lock()


def _windows_job():
    global _job
    import ctypes as c
    from ctypes import wintypes as w
    with _lock:
        if _job is not None:
            return _job
        class BASIC(c.Structure):
            _fields_ = [('ProcessTime', c.c_longlong), ('JobTime', c.c_longlong),
                        ('Flags', w.DWORD), ('MinWS', c.c_size_t), ('MaxWS', c.c_size_t),
                        ('Active', w.DWORD), ('Affinity', c.c_size_t),
                        ('Priority', w.DWORD), ('Scheduling', w.DWORD)]
        class IO(c.Structure):
            _fields_ = [(n, c.c_ulonglong) for n in ('read', 'write', 'other', 'rb', 'wb', 'ob')]
        class EXTENDED(c.Structure):
            _fields_ = [('Basic', BASIC), ('IO', IO), ('ProcessMemory', c.c_size_t),
                        ('JobMemory', c.c_size_t), ('PeakProcess', c.c_size_t),
                        ('PeakJob', c.c_size_t)]
        k = c.WinDLL('kernel32', use_last_error=True)
        k.CreateJobObjectW.argtypes = [c.c_void_p, w.LPCWSTR]
        k.CreateJobObjectW.restype = w.HANDLE
        k.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]
        k.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        k.CloseHandle.argtypes = [w.HANDLE]
        handle = k.CreateJobObjectW(None, None)
        if not handle:
            raise c.WinError(c.get_last_error())
        info = EXTENDED()
        info.Basic.Flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(handle, 9, c.byref(info), c.sizeof(info)):
            err = c.get_last_error()
            k.CloseHandle(handle)
            raise c.WinError(err)
        _job = (k, handle)
        return _job


def spawn_managed(args, **kwargs):
    if sys.platform != 'win32':
        return subprocess.Popen(args, **kwargs)
    import ctypes as c
    from ctypes import wintypes as w
    k, job = _windows_job()
    # Assign before the child can execute or spawn its own descendants.
    kwargs['creationflags'] = kwargs.get('creationflags', 0) | 0x4  # CREATE_SUSPENDED
    proc = subprocess.Popen(args, **kwargs)
    try:
        if not k.AssignProcessToJobObject(job, w.HANDLE(int(proc._handle))):
            raise c.WinError(c.get_last_error())
        ntdll = c.WinDLL('ntdll')
        ntdll.NtResumeProcess.argtypes = [w.HANDLE]
        ntdll.NtResumeProcess.restype = c.c_long
        if ntdll.NtResumeProcess(w.HANDLE(int(proc._handle))) != 0:
            raise OSError('无法恢复受管子进程')
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    return proc


def cleanup_orphan_ffmpeg(root):
    """Only exact ffmpeg executable names with an output beneath this root."""
    if sys.platform not in ('win32', 'darwin'):
        return 0
    try:
        import psutil
    except ImportError:
        return 0
    root = Path(root).resolve()
    removed = 0
    for proc in psutil.process_iter(['name', 'cmdline']):
        try:
            if (proc.info['name'] or '').lower() not in ('ffmpeg', 'ffmpeg.exe'):
                continue
            args = proc.info['cmdline'] or []
            if not args:
                continue
            output = Path(args[-1])
            if not output.is_absolute() or not output.resolve().is_relative_to(root):
                continue
            proc.kill()
            proc.wait(5)
            removed += 1
        except (psutil.Error, OSError, ValueError):
            continue
    return removed
