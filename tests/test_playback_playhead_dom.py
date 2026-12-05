"""P1：播放头移动后正文与徽标必须跟着变（用仓库真实 JS 执行验证）。

原缺陷（本轮复现）：220 秒素材、候选 A 在 100–110 秒、正式 B 在 200–210 秒，
播放头移到 105/180/205 秒时三次都显示 A 的正文与候选徽标。

本文件从 scam/ui/js/pages/playback.js **抽取真实函数**用 node 执行，
不重写等价逻辑；同时断言 renderControls 在 ontimeupdate / seekTo 里被调用
（那正是"页面不刷新"的根因）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

import pytest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLAYBACK_JS = os.path.join(ROOT, "scam", "ui", "js", "pages", "playback.js")


def _src():
    return open(PLAYBACK_JS, encoding="utf-8").read()


def _extract(name):
    """从源文件抽取一个 function 定义（含函数体）。"""
    pattern = r"function " + re.escape(name) + r"\(\)\s*\{.*?\n\}"
    match = re.search(pattern, _src(), re.S)
    assert match, "未能从 playback.js 抽取 " + name
    return match.group(0)


def _run_node(tmp_path, script):
    node = shutil.which("node")
    if not node:
        pytest.skip("本机没有 node，跳过真实 JS 执行验证")
    path = tmp_path / "harness.js"
    path.write_text(script, encoding="utf-8")
    proc = subprocess.run([node, str(path)], capture_output=True,
                          text=True, encoding="utf-8",
                          errors="replace", timeout=60)
    return proc.stdout.strip()


def test_current_event_picks_correct_event_at_three_positions(tmp_path):
    """真实 currentEvent：105 秒→A，180 秒→null，205 秒→B。"""
    fn = _extract("currentEvent")
    script = fn + """

const base = 1795017600;
const events = [
  {event_id: 'A', t_start: base + 100, t_end: base + 110},
  {event_id: 'B', t_start: base + 200, t_end: base + 210},
];
globalThis.data = {events};
function at(sec) {
  globalThis.position = base + sec;
  const r = currentEvent();
  return r ? r.event_id : null;
}
const out = {};
for (const s of [105, 180, 205]) out[s] = at(s);
console.log(JSON.stringify(out));
"""
    got = json.loads(_run_node(tmp_path, script))
    assert got["105"] == "A", "105 秒应命中候选 A"
    assert got["180"] is None, "180 秒是空档，必须返回 null（不得挂着 A）"
    assert got["205"] == "B", "205 秒应命中正式 B"


def test_current_event_requires_end_time(tmp_path):
    """只有 t_start 没有 t_end 时按瞬时事件处理，不得跨到空档。"""
    fn = _extract("currentEvent")
    script = fn + """

const base = 1795017600;
const events = [{event_id: 'X', t_start: base + 100}];
globalThis.data = {events};
function at(sec) {
  globalThis.position = base + sec;
  const r = currentEvent();
  return r ? r.event_id : null;
}
console.log(JSON.stringify({100: at(100), 130: at(130)}));
"""
    got = json.loads(_run_node(tmp_path, script))
    assert got["100"] == "X"
    assert got["130"] is None, "无结束时间时不应在之后继续命中"


def test_ontimeupdate_calls_render_controls():
    """自然播放推进时必须刷新正文/徽标所在区域。"""
    src = _src()
    i = src.index("ontimeupdate:")
    body = src[i:i + 700]
    assert "renderControls()" in body, \
        "ontimeupdate 未刷新 renderControls，播放头移动后正文不更新"


def test_seekto_calls_render_controls():
    """手动定位同样要刷新正文/徽标。"""
    src = _src()
    i = src.index("function seekTo(")
    body = src[i:i + 1800]
    assert "renderControls()" in body, "seekTo 未刷新 renderControls"


def test_body_and_badge_rendered_in_controls():
    """正文与候选徽标确实在 renderControls 里（挪走就会漏刷）。"""
    src = _src()
    i = src.index("function renderControls(")
    j = src.index("function ", i + 10)
    body = src[i:j]
    assert "playback.nowPlaying" in body, "正文应在这里渲染"
    assert "playback-gate" in body, "候选徽标应在这里渲染"
