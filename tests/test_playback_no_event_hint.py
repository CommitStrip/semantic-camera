"""回放控件：区分「命中事件 / 有录像但无事件 / 全天无录像」三种状态。

原缺陷（本轮复现）：220 秒连续录像里候选 A 在 100–110 秒、正式 B 在
200–210 秒。播放头移到第 180 秒（A、B 之间的空档）时视频有画面、A 的正文
与徽标已清除，但控件显示「这天没有录像」。从第 109 秒自然播放越过第 110 秒
也会复现。

根因：renderControls() 里 currentEvent() 为空时无条件回退到
t('playback.noRecording')，把「有录像但此刻无事件」说成「这天没有录像」。

修复：按当前播放头是否有录像覆盖分三态，用 data-hint 暴露：
  event       命中事件
  no-event    有录像、当前时刻无事件
  no-recording 全天没有录像
"""

from __future__ import annotations

import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src():
    return open(os.path.join(ROOT, "scam", "ui", "js", "pages",
                             "playback.js"), encoding="utf-8").read()


def test_controls_distinguish_three_states():
    """控件必须区分三态，不能一律落回「这天没有录像」。"""
    src = _src()
    i = src.index("function renderControls(")
    j = src.index("function ", i + 10)
    body = src[i:j]
    assert "noEventHere" in body, "缺少「当前时刻无事件」这一态"
    assert "noRecording" in body, "仍要保留「全天无录像」"
    assert "coverageAt" in body, "要靠当前时刻的录像覆盖判断有没有证据"


def test_hint_exposes_data_attribute():
    """data-hint 三个取值都要出现，供前端与验收断言。"""
    src = _src()
    assert "'data-testid': 'playback-hint-state'" in src
    assert "'no-event'" in src
    assert "'no-recording'" in src
    assert "'event'" in src


def test_no_event_copy_exists():
    """「当前时刻无事件」文案要存在且不同于「这天没有录像」。"""
    copy = open(os.path.join(ROOT, "scam", "ui", "js", "copy.js"),
                encoding="utf-8").read()
    assert "noEventHere:" in copy, "缺少 noEventHere 文案"
    i = copy.index("noEventHere:")
    segment = copy[i:i + 60]
    assert "当前时刻无事件" in segment
    assert "这天没有录像" not in segment


def test_hint_only_says_no_recording_when_truly_no_footage():
    """无录像文案必须由覆盖率判定 guarding，而不是 currentEvent 为空就报。"""
    src = _src()
    i = src.index("function renderControls(")
    j = src.index("function ", i + 10)
    body = src[i:j]
    # 第 32 轮：判定拆成"此刻有录像"与"当天有录像"两层。
    assert "available !== false" in body, "要判断分段可用"
    assert ".url" in body, "要判断分段有地址"
    assert "hasFootageHere" in body, "要有「此刻是否有录像」"
    assert "hasFootageToday" in body, "要有「当天是否有录像」"
    # "这天没有录像" 只能在当天也没有录像时出现。
    assert "t('playback.noRecording')" in body
    assert body.count("t('playback.noRecording')") == 1, \
        "noRecording 只应在最后一档出现"
    # 三档文案都在。
    assert "t('playback.noEventHere')" in body
    assert "t('playback.noRecordingHere')" in body
