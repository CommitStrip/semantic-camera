import os
import time
from types import SimpleNamespace

from scam.recorder import RetentionPolicy
from scam.win11_convergence import ConvergenceRuntime, _event_retention, _recording_params
from scam.event_store import EventStore
from tests.test_db_migration_and_pin import _open_and_close_event


def segment(tmp_path, age_days=1):
    stamp = time.time() - age_days * 86400
    folder = tmp_path / time.strftime('%Y-%m-%d', time.localtime(stamp))
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / time.strftime('seg_%Y%m%d-%H%M%S.mp4', time.localtime(stamp))
    path.write_bytes(b'x' * 256)
    os.utime(path, (stamp, stamp))
    return path


def test_one_retention_value():
    venue = {'recording': {'retention_days': 9}, 'events': {'retention_days': 2}}
    camera = {'id': 'c', 'event_retention_days': 1, 'record_retention_days': 4}
    assert _event_retention(venue, [camera]) == {'c': 9}
    assert _recording_params(venue, camera)['retention_days'] == 9
    assert _event_retention({}, [{'id': 'c'}])['c'] == _recording_params({}, {})['retention_days']


def test_capacity_is_distinct_from_age_and_zero_disables_expiry(tmp_path):
    path = segment(tmp_path)
    policy = RetentionPolicy(str(tmp_path), retention_days=0, cap_gb=1e-9)
    assert policy.enforce(dry_run=True) == 1
    assert path.exists()
    assert policy.expired_paths == []
    assert policy.capacity_paths == [str(path)]
    policy.enforce()
    assert not path.exists()


def test_mass_delete_confirmation_and_clock_jump(tmp_path, monkeypatch):
    runtime = ConvergenceRuntime([{'id': 'c', 'source': 'synthetic'}],
        event_db=str(tmp_path / 'e.db'), adapter_factory=lambda c: None,
        event_retention={'c': 7})
    try:
        now = time.time()
        eid = _open_and_close_event(runtime.store, 'c', now-40*86400, now-39*86400)
        result = runtime.run_maintenance(now=now)
        assert result['paused'] == 'confirmation_required'
        token = runtime.health_snapshot()['maintenance']['confirmation_token']
        assert runtime.store.get_event(eid) is not None
        assert not runtime.confirm_cleanup('wrong')
        assert runtime.confirm_cleanup(token)
        assert runtime.run_maintenance(now=now)['events_removed'] == 1
        result = runtime.run_maintenance(now=now+7200)
        assert result['paused'] == 'clock_jump'
        assert runtime.health_snapshot()['maintenance']['last_error'] == 'clock_jump'
    finally:
        runtime.store.close()


def test_capacity_detaches_refs_keeps_event(tmp_path):
    path = segment(tmp_path / 'rec')
    runtime = ConvergenceRuntime([{'id': 'c', 'source': 'synthetic'}],
        event_db=str(tmp_path / 'e.db'), adapter_factory=lambda c: None)
    try:
        now = time.time()
        eid = _open_and_close_event(runtime.store, 'c', now-86400, now-86390)
        runtime.store.add_recording_ref('ref', eid, 'c', str(path), now-86400, 0, 10, now-86400, now-86390)
        assert runtime.store.detach_recording_segments([str(path)]) == 1
        assert runtime.store.get_event(eid) is not None
        assert not runtime.store.recording_refs_of(eid)
        import json
        assert json.loads(runtime.store.get_event(eid)['payload'])['recording_state'] == 'space_cleaned'
    finally:
        runtime.store.close()


def test_live_source_reanchors_and_reconnects_after_clock_jump(monkeypatch):
    from scam.source import CameraSource
    class Source:
        closes = 0
        opens = 0
        def read(self):
            return True, object(), 100.0
        def close(self):
            self.closes += 1
        def open(self):
            self.opens += 1
            return True
    source = CameraSource('c', 'fake')
    source._src = Source()
    source._vus_monotonic = True
    clock = [1000., 100.]
    monkeypatch.setattr('scam.source.time.time', lambda: clock[0])
    monkeypatch.setattr('scam.source.time.monotonic', lambda: clock[1])
    assert source.read()[2] == 1000
    clock[:] = [1010., 101.]
    assert source.read()[2] == 1010
    assert source._src.closes == source._src.opens == 1


def test_storage_cache_and_low_watermark(tmp_path, monkeypatch):
    from scam.storage_safety import StorageUsageCache, low_space, default_cap_gb
    usage = SimpleNamespace(total=100*1024**3, free=4*1024**3)
    assert low_space(usage)
    assert low_space(SimpleNamespace(total=1000*1024**3, free=40*1024**3))
    assert not low_space(SimpleNamespace(total=100*1024**3, free=10*1024**3))
    monkeypatch.setattr('scam.storage_safety.disk_usage', lambda p: usage)
    assert default_cap_gb(str(tmp_path)) == 20
    cache = StorageUsageCache(str(tmp_path))
    (tmp_path / 'a').write_bytes(b'123')
    assert cache.snapshot()['used'] is None
    cache.refresh()
    assert cache.snapshot()['used'] == 3
    monkeypatch.setattr(os, 'walk', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('request walked')))
    assert cache.snapshot()['free'] == usage.free


def test_low_watermark_stops_and_publishes_once(tmp_path, monkeypatch):
    from scam.convergence_bus import ConvergenceBus
    recorder = SimpleNamespace(camera_id='c', storage_root=str(tmp_path / 'rec'),
        retention_days=7, cap_gb=None, current_segment=None, stops=0)
    def stop():
        recorder.stops += 1
    recorder.stop = stop
    recorder.maintain = lambda **kw: (_ for _ in ()).throw(AssertionError('restarted'))
    monkeypatch.setattr('scam.storage_safety.disk_usage', lambda p:
        SimpleNamespace(total=100*1024**3, free=1*1024**3))
    bus = ConvergenceBus()
    runtime = ConvergenceRuntime([{'id': 'c', 'source': 'synthetic'}],
        event_db=str(tmp_path / 'e.db'), adapter_factory=lambda c: None,
        recorders=[recorder], bus=bus)
    try:
        runtime.run_maintenance()
        runtime.run_maintenance()
        assert recorder.stops == 2
        assert len([x for x in bus.replay_since(0) if x['type'] == 'recording_status']) == 1
    finally:
        runtime.store.close()


def test_secret_prefix_is_plaintext_input_and_corrupt_entries_survive(tmp_path, monkeypatch):
    import pytest
    if os.name != 'nt':
        pytest.skip('native Windows DPAPI')
    import json
    from scam import secrets
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    assert secrets.set_secret('literal', 'dpapi:literal-value')
    assert secrets.get_secret('literal') == 'dpapi:literal-value'
    path = secrets.secrets_path()
    raw = json.loads(path.read_text(encoding='utf-8'))
    raw.update(broken='dpapi:invalid!', old='old-value')
    path.write_text(json.dumps(raw), encoding='utf-8')
    assert secrets.get_secret('old') == 'old-value'
    migrated = json.loads(path.read_text(encoding='utf-8'))
    assert migrated['broken'] == 'dpapi:invalid!'


def test_migration_failure_rolls_back_ddl_and_version(tmp_path, monkeypatch):
    import sqlite3
    from scam import event_store
    path = tmp_path / 'rollback.db'
    conn = sqlite3.connect(path)
    original = event_store._check_columns
    def fail_after_alter(connection, required):
        original(connection, required)
        if connection.in_transaction:
            raise RuntimeError('injected')
    monkeypatch.setattr(event_store, '_check_columns', fail_after_alter)
    import pytest
    try:
        with pytest.raises(RuntimeError, match='injected'):
            event_store.init_schema(conn)
        assert not list(conn.execute('PRAGMA table_info(events)'))
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 0
        assert not conn.in_transaction
    finally:
        conn.close()


def test_image_writer_uses_atomic_long_path_helper(tmp_path, monkeypatch):
    import numpy as np
    from scam import platform, image_io
    seen = []
    original = platform.write_bytes_atomic
    def write(path, content, **kwargs):
        seen.append(str(path))
        return original(path, content, **kwargs)
    monkeypatch.setattr(platform, 'write_bytes_atomic', write)
    target = tmp_path / 'image.jpg'
    assert image_io.imwrite(target, np.zeros((8, 8, 3), dtype=np.uint8))
    assert seen == [str(target)]


def test_low_disk_prevents_initial_recording_start(tmp_path, monkeypatch):
    from scam.recorder import SegmentRecorder
    monkeypatch.setattr('scam.storage_safety.disk_usage', lambda p:
        SimpleNamespace(total=100*1024**3, free=1*1024**3))
    recorder = SegmentRecorder('c', 'rtsp://fake', storage_root=str(tmp_path))
    import pytest
    with pytest.raises(RuntimeError, match='low_disk_space'):
        recorder.start()
    assert recorder.proc is None


def test_recorder_restarts_after_wake_gap(tmp_path, monkeypatch):
    from scam.recorder import SegmentRecorder
    recorder = SegmentRecorder('c', 'rtsp://fake', storage_root=str(tmp_path))
    recorder.proc = SimpleNamespace(poll=lambda: None)
    now = time.time()
    recorder._day = time.strftime('%Y-%m-%d', time.localtime(now))
    recorder._last_clock = (now-180, 100)
    monkeypatch.setattr('scam.recorder.time.monotonic', lambda: 280)
    calls = []
    recorder.stop = lambda: calls.append('stop')
    recorder.start = lambda **kw: calls.append('start')
    assert recorder.maintain(now=now)
    assert calls == ['stop', 'start']
