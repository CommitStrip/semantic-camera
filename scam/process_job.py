"""Managed child-process helpers for the NVR runtime.

On Linux a managed spawn is a plain ``subprocess.Popen``; the orphan
cleanup hook is a no-op that reports zero removed processes.
"""
import subprocess


def spawn_managed(args, **kwargs):
    """Spawn a managed child process; equivalent to ``subprocess.Popen``."""
    return subprocess.Popen(args, **kwargs)


def cleanup_orphan_ffmpeg(root):
    """Only exact ffmpeg executable names with an output beneath this root."""
    return 0
