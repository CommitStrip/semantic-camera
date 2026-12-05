"""事件推送转发与详情刷新：后端发布映射 + 前端转发结构。

**未做端到端**：本机没有连续相机，也没有真正长时间运行的事件流，因此
「相机持续观察 → 事件推进 → SSE 长连接推送 → 浏览器里已打开的详情自动重绘」
这条完整链路在本文件里**没有**被验证。最后一条用例只走到「运行时 → 进程内
总线」；总线之后（HTTP SSE 帧、浏览器 EventSource、DOM 重绘）都不在覆盖范围。

真行为验证（跑真代码、断言真调用）
--------------------------------
``scam/win11_convergence.py::ConvergenceRuntime._publish_decision`` 把投影动作
映射成总线事件类型。用假 bus 记录调用，逐条验证：

- ``opened``   → ``event_opened``
- ``closed``   → ``event_closed``
- ``updated``  → ``event_updated``
- ``advanced`` → ``event_advanced``
- 映射表以外的动作（``attached`` / ``archived_late`` / ``unassociated`` 等，
  都是 ``EventProjector`` 真会发出的动作）一条都不发布；
- 没有总线、或总线自己抛异常时，发布失败不得影响主链。

除假 bus 直调外还有两条真链路：用真实 ``EventProjector`` 观察同一事件两次
得到 opened + advanced，按运行时同样的顺序喂给 ``_publish_decision``；以及
真的 ``start()`` 一个合成相机运行时，断言总线里确实出现 ``event_advanced``。

源码结构断言（不执行 JS）
------------------------
前端是原生 ES module，仓库里没有 JS 运行时。按既有做法（见
``tests/test_model_panel.py``、``tests/test_l3_availability.py``、
``tests/test_sse_frontend.py``），这里读模块源码、断言关键结构存在且彼此一致：

- ``js/main.js`` 的 ``EVENT_STREAM_TYPES`` 恰好等于后端会发布的四种类型；
- ``js/main.js`` 的 ``onStream`` 只在类型命中集合时转发给 home 与 events 两页；
- ``js/pages/events.js`` 的 ``onStream`` 先刷列表，且仅当
  ``payload.event_id === selectedId`` 时才重拉已打开的详情。

这些断言**证明不了**浏览器里的实际渲染，只能证明接线结构没被改掉。
"""

from __future__ import annotations

import re
import time
import types

import numpy as np
import pytest

from scam.convergence_bus import ConvergenceBus
from scam.event_projector import ProjectorDecision
from scam.observation import Observation
from scam.win11_convergence import ConvergenceRuntime
from tests.ui_assets import read_ui_js

#: 动作 → 总线事件类型。与生产 ``_publish_decision`` 的 mapping 一一对应；
#: 同时也是前端 ``EVENT_STREAM_TYPES`` 必须覆盖的集合（跨语言契约）。
EVENT_TYPES = {
    "opened": "event_opened",
    "closed": "event_closed",
    "updated": "event_updated",
    "advanced": "event_advanced",
}

#: 投影器真会发出、但**不**该触发事件推送的动作（外加两个不存在的动作）。
SILENT_ACTIONS = ("dropped_duplicate", "archived_late", "unassigned_late",
                  "attached", "unassociated", "", "no_such_action")


class RecordingBus:
    """最小假总线：只记录 ``publish`` 调用，不投递、不排队。"""

    def __init__(self, raises=None):
        self.calls = []
        self._raises = raises

    def publish(self, event_type, **fields):
        self.calls.append((event_type, fields))
        if self._raises is not None:
            raise self._raises

    def types(self):
        return [event_type for event_type, _fields in self.calls]


@pytest.fixture()
def runtime(tmp_path):
    """不启动线程的收敛运行时：只为了拿到 ``_publish_decision`` 与投影器。"""
    instance = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda camera: None)
    try:
        yield instance
    finally:
        instance.store.close()


# -- 后端：发布映射（假 bus 记录调用）------------------------------------


@pytest.mark.parametrize("action,event_type", sorted(EVENT_TYPES.items()))
def test_publish_decision_uses_mapped_event_type(runtime, action, event_type):
    """四种动作各自映射到自己的事件类型，且事件 id 原样带给总线。"""
    bus = RecordingBus()
    runtime.bus = bus
    runtime._publish_decision(
        ProjectorDecision(action=action, event_id="ev-1", reason="test"))
    assert bus.types() == [event_type], bus.calls
    assert bus.calls[0][1] == {"event_id": "ev-1"}, "事件 id 必须原样带给总线"


@pytest.mark.parametrize("action", SILENT_ACTIONS)
def test_publish_decision_ignores_unmapped_action(runtime, action):
    """映射表以外的动作不发布——去重/归档/附加都不能冒充事件变化。"""
    bus = RecordingBus()
    runtime.bus = bus
    runtime._publish_decision(
        ProjectorDecision(action=action, event_id="ev-1", reason="test"))
    assert bus.calls == [], "不该为动作 %r 发布推送" % (action,)


def test_publish_decision_without_bus_returns_silently(runtime):
    """没有总线时安静返回（工作台可以完全不接 SSE）。"""
    runtime.bus = None
    runtime._publish_decision(
        ProjectorDecision(action="opened", event_id="ev-1", reason="test"))


def test_publish_decision_tolerates_object_without_bus():
    """连 ``bus`` 属性都没有时也必须安静返回（getattr 缺省分支）。"""
    ConvergenceRuntime._publish_decision(
        types.SimpleNamespace(),
        ProjectorDecision(action="opened", event_id="ev-1", reason="test"))


def test_publish_decision_swallows_bus_failure(runtime):
    """总线自己炸了，不得把异常带回事件写入主链。"""
    bus = RecordingBus(raises=RuntimeError("bus down"))
    runtime.bus = bus
    runtime._publish_decision(
        ProjectorDecision(action="advanced", event_id="ev-1", reason="test"))
    assert len(bus.calls) == 1, "已经尝试过发布"


# -- 后端：真实投影链与真实运行时 ---------------------------------------


def test_real_projector_chain_publishes_opened_then_advanced(runtime):
    """真投影器推进同一事件：总线按 opened → advanced 的顺序收到两次通知。

    这是长事件在闭合前能看见过程的**前提**——漏掉 advanced，长事件在
    闭合前对界面完全不可见。
    """
    bus = RecordingBus()
    runtime.bus = bus
    observations = [
        Observation.build(camera_id="cam1", run_id="r1", kind="motion",
                          observed_at=1000.0, frame_id="f1"),
        Observation.build(camera_id="cam1", run_id="r1", kind="motion",
                          observed_at=1005.0, frame_id="f2"),
    ]
    for observation in observations:
        for decision in runtime.projector.observe(observation):
            runtime._publish_decision(decision)
    assert bus.types() == ["event_opened", "event_advanced"], bus.calls
    event_ids = {fields["event_id"] for _type, fields in bus.calls}
    assert len(event_ids) == 1, "两次通知必须指向同一个事件"
    assert None not in event_ids


def test_quiesce_close_publishes_event_closed(runtime):
    """静默闭合同样要发布：否则界面停在「进行中」。"""
    bus = RecordingBus()
    runtime.bus = bus
    for decision in runtime.projector.observe(Observation.build(
            camera_id="cam1", run_id="r1", kind="motion",
            observed_at=1000.0, frame_id="f1")):
        runtime._publish_decision(decision)
    assert bus.types() == ["event_opened"]
    for decision in runtime.projector.tick(1120.0):
        runtime._publish_decision(decision)
    assert bus.types() == ["event_opened", "event_closed"], bus.calls


class AdvancingAdapter:
    """合成相机：先空帧、再连续几帧运动，制造「建事件 + 推进」。"""

    run_id = "r1"

    def __init__(self, total=20, active=(3, 16)):
        self.n = 0
        self.total = total
        self.active = active

    def read_frame(self):
        self.n += 1
        if self.n > self.total:
            time.sleep(0.05)
            return False, None, [], None
        observed_at = time.time() + self.n * 0.05
        observations = []
        if self.active[0] <= self.n <= self.active[1]:
            observations = [Observation.build(
                camera_id="cam1", run_id="r1", kind="motion",
                observed_at=observed_at, frame_id="f%d" % self.n)]
        return (True, np.zeros((360, 640, 3), np.uint8), observations,
                observed_at)

    def close(self):
        pass


def test_started_runtime_publishes_event_advanced(tmp_path):
    """真 start() 的运行时把「推进」推上总线（到进程内总线为止）。"""
    bus = ConvergenceBus()
    instance = ConvergenceRuntime(
        [{"id": "cam1", "source": "synthetic"}],
        event_db=str(tmp_path / "events.db"),
        adapter_factory=lambda camera: AdvancingAdapter(),
        quiesce_s=0.5, bus=bus)
    instance.start()
    try:
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if "event_advanced" in [item["type"]
                                    for item in bus.replay_since(0)]:
                break
            time.sleep(0.05)
        time.sleep(0.2)
        published = [item["type"] for item in bus.replay_since(0)]
    finally:
        instance.stop()
    assert "event_advanced" in published, (
        "总线里只有 %r；errors=%s" % (published, instance.status()["errors"]))
    assert "event_opened" in published


# -- 前端：源码结构断言（不执行 JS）-------------------------------------


def _event_stream_types() -> set:
    """从 main.js 抠出 ``EVENT_STREAM_TYPES`` 集合字面量的成员。"""
    source = read_ui_js("main.js")
    match = re.search(
        r"const EVENT_STREAM_TYPES = new Set\(\[(.*?)\]\);", source, re.S)
    assert match is not None, "main.js 里找不到 EVENT_STREAM_TYPES 声明"
    return set(re.findall(r"'([^']+)'", match.group(1)))


def _main_stream_handler() -> str:
    """main.js 里 ``onStream`` 的函数体（截到下一个函数声明之前）。"""
    source = read_ui_js("main.js")
    start = source.index("function onStream(payload) {")
    end = source.index("function refreshPageFromStream()")
    assert start < end, "onStream 与 refreshPageFromStream 的先后顺序变了"
    return source[start:end]


def _events_stream_handler() -> str:
    """events.js 里导出的 ``onStream`` 函数体。"""
    source = read_ui_js("pages/events.js")
    start = source.index("export function onStream(payload) {")
    end = source.index("export default { mount, onStream };")
    assert start < end, "events.js 的 onStream 位置变了"
    return source[start:end]


def test_stream_type_set_matches_backend_mapping():
    """跨语言契约：前端认的事件类型必须与后端发布的四种完全一致。"""
    declared = _event_stream_types()
    assert declared == set(EVENT_TYPES.values()), declared
    assert len(declared) == 4, "多出来的类型会被当业务推送处理"


def test_main_forwards_event_pushes_to_home_and_events():
    """命中集合时同时转发给首页与事件页；未命中不转发。"""
    body = _main_stream_handler()
    assert "EVENT_STREAM_TYPES.has(type)" in body, "必须按集合过滤"
    assert "PAGES.home" in body and "PAGES.events" in body, "两个页面都要收到"
    assert body.count("page.onStream(payload)") == 2, "首页与事件页各转发一次"
    # 转发只在集合命中时发生：判断在转发之前。
    assert body.index("EVENT_STREAM_TYPES.has(type)") < body.index(
        "page.onStream(payload)")
    # 状态层的 stream 事件确实接到了这个处理器。
    assert "subscribe('stream', onStream);" in read_ui_js("main.js")
    # 被转发的两页都真的导出了 onStream（否则转发是空转）。
    assert "export function onStream" in read_ui_js("pages/home.js")
    assert "export function onStream" in read_ui_js("pages/events.js")


def test_events_page_refreshes_detail_only_for_selected_event():
    """列表先刷；仅当推送的事件就是打开的那条时，才重拉详情。"""
    body = _events_stream_handler()
    assert "const touched = payload && payload.event_id;" in body
    guard = "if (!touched || !selectedId || touched !== selectedId) return;"
    assert guard in body, "必须按 event_id === selectedId 决定是否刷详情"
    assert "detail = await api.uiEventDetail(selectedId);" in body
    repaint = body.index("repaintList(filters)")
    guard_at = body.index(guard)
    detail_at = body.index("api.uiEventDetail(selectedId)")
    assert repaint < guard_at < detail_at, (
        "顺序必须是：先刷列表 → 再判断是否刷详情 → 才拉详情")
    # 等详情期间可能换了选中项：重拉之后必须再判一次，避免把旧事件画上去。
    # 第二次用的是更严的条件（还要求挂载序号没变），不是第一道闸门的复读。
    recheck = "if (seq !== mountSeq || touched !== selectedId) return;"
    assert recheck in body, "详情返回后要按最新选中项再判一次"
    assert body.index(recheck) > detail_at, "二次判定必须在详情拿到之后"
