"""场所基线：历史不足就说不知道；偏离要给倍数，且只标注不压制。"""

from __future__ import annotations

import time

import pytest

from scam.attention_baseline import MIN_DAYS, deviation, profile, render_text
from scam.event_projector import EventProjector
from scam.event_store import EventStore
from scam.observation import Observation


def _stamp(days_back, hour, minute=0, now=None):
    now = now if now is not None else time.time()
    local = time.localtime(now)
    midnight = time.mktime((local.tm_year, local.tm_mon, local.tm_mday,
                            0, 0, 0, 0, 0, -1))
    return midnight - days_back * 86400 + hour * 3600 + minute * 60


def _add_events(db, stamps):
    # 必须按时间升序喂：乱序会被投影器当成"迟到观察"归档，不会开事件。
    with EventStore(str(db)) as store:
        for index, stamp in enumerate(sorted(stamps)):
            EventProjector(store).observe(Observation.build(
                camera_id="cam1", run_id="r%d-%d" % (index, stamp),
                kind="motion", observed_at=stamp,
                frame_id="f%d-%d" % (index, stamp)))


def _now_at(hour, minute=30, day_offset=0):
    """当前时间固定到某小时，便于和基线对齐。"""
    return _stamp(-day_offset, hour, minute)


def test_profile_empty_db(tmp_path):
    db = tmp_path / "events.db"
    with EventStore(str(db)):
        pass
    learned = profile(str(db))
    assert learned["hours"] == {}
    assert learned["samples_days"] == 0


def test_deviation_unknown_without_history(tmp_path):
    db = tmp_path / "events.db"
    with EventStore(str(db)):
        pass
    result = deviation(str(db))
    assert result["level"] == "unknown"
    assert result["reason"] == "insufficient_history"


def test_deviation_normal_and_quiet(tmp_path):
    db = tmp_path / "events.db"
    now = _now_at(10)
    stamps = []
    for days_back in range(1, MIN_DAYS + 3):
        for index in range(4):
            stamps.append(_stamp(days_back, 10, index * 10, now=now))
    _add_events(db, stamps)
    learned = profile(str(db), now=now)
    assert learned["samples_days"] >= MIN_DAYS
    assert learned["hours"]["10"]["median"] == pytest.approx(4.0)
    # 当前这一小时没有事件 -> 明显安静
    quiet = deviation(str(db), now=now, window_min=60, learned=learned)
    assert quiet["level"] == "quiet"
    assert quiet["current"] == 0
    assert quiet["baseline"] == pytest.approx(4.0)


def test_deviation_unusual_on_spike(tmp_path):
    db = tmp_path / "events.db"
    now = _now_at(10)
    stamps = []
    for days_back in range(1, MIN_DAYS + 3):
        for index in range(4):
            stamps.append(_stamp(days_back, 10, index * 10, now=now))
    # 最近一小时内来了一波（与基线 4/h 相比 3 倍以上）
    for index in range(15):
        stamps.append(now - 55 * 60 + index * 180)
    _add_events(db, stamps)
    learned = profile(str(db), now=now)
    result = deviation(str(db), now=now, window_min=60, learned=learned)
    assert result["level"] == "unusual"
    assert result["current"] >= 12
    assert result["ratio"] and result["ratio"] > 3.0


def test_render_text_is_explicitly_not_an_alert(tmp_path):
    db = tmp_path / "events.db"
    with EventStore(str(db)):
        pass
    text = render_text(deviation(str(db)))
    assert "不是告警" in text


def test_daily_report_includes_baseline(tmp_path):
    from scam.daily_report import build
    db = tmp_path / "events.db"
    now = _now_at(10)
    stamps = []
    for days_back in range(1, MIN_DAYS + 3):
        for index in range(4):
            stamps.append(_stamp(days_back, 10, index * 10, now=now))
    _add_events(db, stamps)
    report = build(str(db), since=now - 86400.0, until=now)
    assert "baseline" in report
    assert report["baseline"]["level"] in ("quiet", "normal", "unusual",
                                           "unknown")


def test_http_baseline_endpoint(tmp_path):
    import json
    import threading
    import urllib.request
    from scam.server import WorkbenchServer, WorkbenchState
    db = tmp_path / "events.db"
    with EventStore(str(db)):
        pass
    state = WorkbenchState(str(tmp_path / "old.db"))
    state.convergence_db = str(db)
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = "http://%s:%d/api/baseline" % server.server_address[:2]
        with urllib.request.urlopen(url, timeout=15) as response:
            payload = json.loads(response.read())
        assert "profile" in payload and "deviation" in payload
    finally:
        server.shutdown()
        server.server_close()
