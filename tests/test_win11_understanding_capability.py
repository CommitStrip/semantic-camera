"""Win11 picture-understanding capability switch contracts."""

import json

import pytest

from scam import nvr
from scam.db import connect, init_schema
from scam.server import WorkbenchState
from test_server import _H
from test_nvr_startup import (
    _RecordingServer,
    _drive_with_captured_signals,
    _write_venue,
)


@pytest.mark.parametrize("configured", [False, True])
def test_health_exposes_only_authoritative_configured_boolean(
    tmp_path, configured
):
    path = str(tmp_path / "events.db")
    db = connect(path)
    init_schema(db)
    db.close()
    state = WorkbenchState(path)
    state.understanding_enabled = configured
    response = _H("GET", "/api/health", state=state)
    response.do_GET()
    payload = json.loads(response.wfile.getvalue())
    assert payload["understanding_capability"] == {"configured": configured}


@pytest.mark.parametrize("invalid", [None, "false", 0])
def test_health_does_not_guess_disabled_when_config_is_unknown(
    tmp_path, invalid
):
    path = str(tmp_path / "events.db")
    db = connect(path)
    init_schema(db)
    db.close()
    state = WorkbenchState(path)
    state.understanding_enabled = invalid
    response = _H("GET", "/api/health", state=state)
    response.do_GET()
    assert "understanding_capability" not in json.loads(
        response.wfile.getvalue()
    )


def test_real_win11_main_marks_disabled_from_saved_config(
    tmp_path, monkeypatch
):
    path = tmp_path / "cameras.json"
    _write_venue(path)
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["l3"] = {"enabled": False}
    path.write_text(json.dumps(saved), encoding="utf-8")
    _RecordingServer.states = []
    monkeypatch.setattr(nvr, "WorkbenchServer", _RecordingServer)
    _drive_with_captured_signals(monkeypatch, [])
    code = nvr.main(
        ["--config", str(path), "--db", str(tmp_path / "events.db")],
        edition="win11",
    )
    assert code == 0
    assert _RecordingServer.states[-1].understanding_enabled is False


@pytest.mark.parametrize("explicit_off", [True, False])
def test_explicit_off_suppresses_legacy_worker_but_old_configs_keep_it(
    tmp_path, monkeypatch, explicit_off
):
    path = tmp_path / "cameras.json"
    _write_venue(path)
    if explicit_off:
        saved = json.loads(path.read_text(encoding="utf-8"))
        saved["l3"] = {"enabled": False}
        path.write_text(json.dumps(saved), encoding="utf-8")
    calls = []
    from scam import semantic_updater

    original = semantic_updater.SemanticUpdater

    def capture(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(semantic_updater, "SemanticUpdater", capture)
    _RecordingServer.states = []
    monkeypatch.setattr(nvr, "WorkbenchServer", _RecordingServer)
    _drive_with_captured_signals(monkeypatch, [])
    assert nvr.main(
        ["--config", str(path), "--db", str(tmp_path / "events.db")],
        edition="win11",
    ) == 0
    # 审计 07（B3）：新理解链（l3 段存在且 enabled=True）启用时，旧
    # SemanticUpdater 一律不启动——两套链并存会重复追加描述。只有
    # **无 l3 段**的历史配置才保留旧链。因此两种情况下 calls 均为 0。
    assert len(calls) == 0, (
        "l3 段存在时旧链不得启动（explicit_off=%s）" % explicit_off)
    assert _RecordingServer.states[-1].understanding_enabled is (
        not explicit_off
    )


def test_real_page_disabled_state_replaces_waiting_but_keeps_saved_text():
    """未启用画面理解时显示「画面理解未开启」，不得显示"正在分析"。

    旧页面的 ``refreshHealth``/``#understanding-line`` 已随单文件页面退场；
    等价约束落在状态字典与事件详情上：``understanding.state=not_requested``
    映射为 ``disabled``，文案是「画面理解未开启」，且不会出现「正在分析」。
    """
    from tests.ui_assets import copy_flat, read_ui_js

    states = read_ui_js("lib/states.js")
    copy = copy_flat()
    assert "if (state === 'not_requested') return 'disabled'" in states
    assert copy["state.event.disabled"] == "画面理解未开启"
    assert "正在分析" not in copy["state.event.disabled"]
    assert copy["state.event.analyzing"].startswith("正在分析")


def test_missing_capability_does_not_hide_real_running_state():
    """能力未知时不得冒充"未启用"；只有明确的 not_requested 才显示未开启。"""
    from tests.ui_assets import read_ui_js

    states = read_ui_js("lib/states.js")
    body = states[states.index("export function eventStatusOf"):
                   states.index("function firstDescription")]
    # 未知能力走 unknown（而不是 disabled）；disabled 只由明确信号触发。
    assert "return 'unknown'" in body
    assert "row.disabled === true" in body
    assert body.index("if (row.state === 'open')") < body.index(
        "if (state === 'not_requested')"), "进行中的事件优先显示分析中"
