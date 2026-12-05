"""Win11 hardening contracts; all writable state belongs to tmp_path."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time

import pytest


def _utf8_env():
    return dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8')


def test_exclusive_bind():
    from scam.server import WorkbenchServer
    first = WorkbenchServer(None, port=0)
    try:
        assert first.allow_reuse_address is False
        with pytest.raises(OSError):
            WorkbenchServer(None, port=first.server_port)
    finally:
        first.server_close()


def test_lock_real_process_and_runtime(tmp_path):
    from scam.instance_lock import InstanceLock, running_address, write_runtime
    with InstanceLock(tmp_path):
        write_runtime(tmp_path, '127.0.0.1', 8612)
        assert running_address(tmp_path) == 'http://127.0.0.1:8612'
        code = ('from scam.instance_lock import InstanceLock; import sys; '
                'lock=InstanceLock(sys.argv[1]); '
                'sys.exit(0 if lock.acquire() else 3)')
        proc = subprocess.run([sys.executable, '-c', code, str(tmp_path)],
                              capture_output=True, timeout=15, env=_utf8_env())
        assert proc.returncode == 3
    with InstanceLock(tmp_path):
        pass


def test_port_fallback_real_process(tmp_path):
    code = '''
import json, sys
from scam.server import WorkbenchServer
from scam.instance_lock import bind_workbench
s=bind_workbench(WorkbenchServer, None, root=sys.argv[1], port=8600)
print(s.server_port, flush=True)
sys.stdin.readline()
s.server_close()
'''
    with socket.socket() as occupied:
        if sys.platform == 'win32':
            occupied.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            occupied.bind(('127.0.0.1', 8600))
        except OSError:
            pytest.skip('8600 already occupied by external process')
        occupied.listen()
        p = subprocess.Popen([sys.executable, '-c', code, str(tmp_path)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding='utf-8',
                             errors='replace', env=_utf8_env())
        try:
            # communicate bounds the complete real process, including output read.
            out, err = p.communicate('\n', timeout=20)
            assert p.returncode == 0, err
            port = int(out.strip())
            assert 8601 <= port <= 8619
            assert json.loads((tmp_path/'storage/runtime.json').read_text())['port'] == port
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()


def test_recorder_tcp_and_watchdog(tmp_path):
    from scam.recorder import SegmentRecorder
    from scam.platform import find_ffmpeg
    if not find_ffmpeg():
        pytest.skip('ffmpeg not installed')
    accepted = threading.Event()
    stop = threading.Event()
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        listener.settimeout(.1)
        def blackhole():
            peers = []
            try:
                while not stop.is_set():
                    try:
                        peer, _ = listener.accept()
                        peers.append(peer)
                        accepted.set()
                    except socket.timeout:
                        continue
            finally:
                for peer in peers:
                    peer.close()
        thread = threading.Thread(target=blackhole)
        thread.start()
        r = SegmentRecorder('test', f'rtsp://127.0.0.1:{listener.getsockname()[1]}/x',
                            storage_root=str(tmp_path), segment_seconds=1)
        try:
            args = r.ffmpeg_args('ffmpeg', 'out.mp4')
            assert args[args.index('-rtsp_transport')+1] == 'tcp'
            assert args[args.index('-timeout')+1] == '10000000'
            r.start()
            old = r.proc
            assert accepted.wait(5)
            time.sleep(2.2)
            assert old.poll() is None, 'the watchdog must replace a live stalled ffmpeg'
            assert r.maintain()
            assert old.poll() is not None
            assert r.proc.pid != old.pid
            assert r.last_segment_age_s is not None
        finally:
            r.stop()
            stop.set()
            thread.join(2)


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows Job Object')
def test_job_kills_child_after_parent_killed(tmp_path):
    import psutil
    code = '''
from scam.process_job import spawn_managed
import sys, time
p=spawn_managed([sys.executable, '-c', 'import time; time.sleep(90)'])
print(p.pid, flush=True)
time.sleep(90)
'''
    parent = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, encoding='utf-8',
                              errors='replace', env=_utf8_env())
    child = None
    try:
        child_pid = int(parent.stdout.readline())
        child = psutil.Process(child_pid)
        parent.kill()
        parent.wait(10)
        child.wait(10)
        assert not psutil.pid_exists(child_pid)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()
        if child is not None and child.is_running():
            child.kill()


def test_bounded_caches():
    from scam.bounded_cache import LRUCounter
    cache = LRUCounter(2)
    cache['a'] = 1
    cache['b'] = 1
    assert cache.get('a') == 1
    cache['c'] = 1
    assert list(cache) == ['a', 'c']
    text = Path('scam/win11_l2_runtime.py').read_text(encoding='utf-8')
    assert 'deque(maxlen=' in text


def test_bundle_ffmpeg_priority(tmp_path, monkeypatch):
    from scam.platform import find_ffmpeg
    (tmp_path/'bin').mkdir()
    exe = tmp_path/'bin/ffmpeg.exe'
    exe.write_bytes(b'fixture')
    monkeypatch.setattr(sys, '_MEIPASS', str(tmp_path), raising=False)
    assert find_ffmpeg() == str(exe)
    assert not Path('build/win11/语义摄像头.spec').exists()


def test_ready_checks(tmp_path, monkeypatch):
    from scam.startup_checks import startup_checks
    checks = startup_checks(tmp_path, module_available=lambda name: False)
    assert set(checks) >= {'ffmpeg', 'onnxruntime', 'detector_model', 'vus_manifest',
                           'ui_resources', 'data_writable', 'disk_space', 'local_l2_l3'}
    assert checks['data_writable']['ok'] is True
    assert checks['disk_space']['free_bytes'] > 0
    assert checks['local_l2_l3']['ok'] is False
    assert '未包含 torch' in checks['local_l2_l3']['message']


def test_camera_probe_deadline():
    from scam.camera_probe import probe_camera
    release = threading.Event()
    def blocked(_target):
        release.wait(10)
        return {'ok': False}
    try:
        started = time.monotonic()
        result = probe_camera('rtsp', 'rtsp://invalid/x', timeout_s=.05, capture=blocked)
        assert time.monotonic() - started < .5
        assert result['reasons'] == ['timeout']
    finally:
        release.set()


@pytest.mark.parametrize('module,function', [('win11_launcher', 'main'), ('win11', 'main'),
                          ('win11_desktop', 'desktop_main'), ('win11_convergence', 'main')])
def test_all_entries_reject_second_process(tmp_path, module, function):
    from scam.instance_lock import InstanceLock, write_runtime
    env = dict(os.environ, LOCALAPPDATA=str(tmp_path), PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
    env['PYTHONUTF8'] = '1'
    root = tmp_path/'semantic-camera'
    with InstanceLock(root):
        write_runtime(root, '127.0.0.1', 8614)
        code = (f'from scam.{module} import {function}; '
                f'import sys; sys.exit({function}([]))')
        proc = subprocess.run([sys.executable, '-c', code], capture_output=True,
                              env=env, timeout=25)
        assert proc.returncode == 3, proc.stderr.decode('utf-8', errors='replace')
        assert b'http://127.0.0.1:8614' in proc.stdout


def test_ready_http_checks(tmp_path):
    from scam.server import WorkbenchServer, WorkbenchState
    from urllib.request import urlopen
    state = WorkbenchState(str(tmp_path/'test.db'))
    server = WorkbenchServer(state, port=0)
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    try:
        with urlopen(f'http://127.0.0.1:{server.server_port}/api/ready', timeout=10) as response:
            payload = json.load(response)
        assert 'checks' in payload
        assert payload['checks']['data_writable']['ok']
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows process cleanup')
def test_cleanup_real_orphan_ffmpeg(tmp_path):
    import psutil
    from scam.platform import find_ffmpeg
    from scam.process_job import cleanup_orphan_ffmpeg
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        pytest.skip('ffmpeg not installed')
    args = [ffmpeg, '-nostdin', '-loglevel', 'error', '-re', '-f', 'lavfi', '-i',
            'color=size=16x16:rate=1', '-c:v', 'mpeg4', '-f', 'mp4', str(tmp_path/'orphan.mp4')]
    code = ('import subprocess,sys,json; '
            'p=subprocess.Popen(json.loads(sys.argv[1]), stdin=subprocess.DEVNULL, '
            'stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print(p.pid)')
    parent = subprocess.run([sys.executable, '-c', code, json.dumps(args)],
                            capture_output=True, text=True, encoding='utf-8',
                            errors='replace', env=_utf8_env(), timeout=10)
    assert parent.returncode == 0
    child = psutil.Process(int(parent.stdout.strip()))
    try:
        assert cleanup_orphan_ffmpeg(tmp_path/'other') == 0
        assert child.is_running()
        assert cleanup_orphan_ffmpeg(tmp_path) == 1
        child.wait(5)
    finally:
        if child.is_running():
            child.kill()


def test_port_errors_are_chinese_and_bounded(tmp_path):
    from scam.instance_lock import bind_workbench
    for code, hint in [(10013, '访问被系统拒绝'), (10048, '占用')]:
        attempted = []
        def fail(state, *, host, port):
            attempted.append(port)
            err = OSError('raw socket failure')
            err.winerror = code
            raise err
        with pytest.raises(OSError, match=hint):
            bind_workbench(fail, None, root=tmp_path)
        assert attempted == list(range(8600, 8620))


def test_windows_cleanup_dependency_is_declared():
    import tomllib
    project = tomllib.loads(Path('pyproject.toml').read_text(encoding='utf-8'))
    assert any(dep.startswith('psutil') and 'win32' in dep
               for dep in project['project']['dependencies'])


def test_builder_bundles_ffmpeg_without_upx(tmp_path, monkeypatch):
    import runpy
    import shutil
    exe = tmp_path/'ffmpeg.exe'
    exe.write_bytes(b'fixture')
    monkeypatch.setattr(shutil, 'which', lambda name: str(exe))
    builder = runpy.run_path('packaging/build_win11_full_backend.py')
    command = builder['argv']('sideload', tmp_path/'dist', tmp_path/'work', tmp_path/'spec')
    assert '--noupx' in command
    assert command[command.index('--add-binary')+1] == str(exe)+os.pathsep+'bin'
