"""时间映射不变量：观察时间永不落在未来（实测负时延回归）。"""

from __future__ import annotations

from scam.vus_adapter import VusObservationAdapter


class Clock:
    def __init__(self, value=1_700_000_000.0):
        self.value = value

    def __call__(self):
        return self.value


class Source:
    def read(self):
        return False, None, None


def _adapter(clock):
    return VusObservationAdapter(camera_id="cam1", run_id="run1",
                                 pipeline=object(), source=Source(),
                                 clock=clock)


def test_mapping_never_exceeds_wall_clock():
    """媒体时间轴跑得比墙钟快时，映射结果不得落在未来。"""
    clock = Clock()
    adapter = _adapter(clock)
    first = adapter._map_time(0.0)
    assert first == clock.value
    # 媒体时间前进 5 秒，墙钟只前进 0.1 秒 → 必须重新锚定到当前墙钟。
    clock.value += 0.1
    mapped = adapter._map_time(5.0)
    assert mapped <= clock.value
    assert mapped == clock.value
    assert adapter._reanchors == 1


def test_mapping_preserves_intervals_when_slower_than_clock():
    clock = Clock()
    adapter = _adapter(clock)
    start = adapter._map_time(0.0)
    clock.value += 2.0
    later = adapter._map_time(1.0)          # 媒体只前进 1 秒
    assert later > start
    assert later <= clock.value
    assert adapter._reanchors == 0


def test_reanchor_count_is_exposed_for_audit():
    clock = Clock()
    adapter = _adapter(clock)
    adapter._map_time(0.0)
    for step in range(3):
        clock.value += 0.01
        adapter._map_time(10.0 * (step + 1))
    assert adapter._reanchors == 3
