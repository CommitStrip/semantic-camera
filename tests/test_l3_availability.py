"""本地理解能力探测：缺依赖必须明确说出来，而不是静默失效。"""

from __future__ import annotations

import json
import threading
import urllib.request

import pytest

from scam.l3_availability import (REQUIRED_MODULES,
                                  local_understanding_availability)


def test_reports_unavailable_with_actionable_reason(monkeypatch):
    """缺依赖时不能说"不可用"就完事，要说清缺什么、该怎么办。"""
    import scam.l3_availability as mod
    monkeypatch.setattr(mod, "_has_module", lambda name: False)
    available, reason = mod.local_understanding_availability()
    assert available is False
    assert reason
    for name in REQUIRED_MODULES:
        assert name in reason
    assert "云端" in reason          # 给出可行替代方案


def test_partial_dependency_is_unavailable(monkeypatch):
    """只装了 transformers 没有 torch 同样不可用。"""
    import scam.l3_availability as mod
    monkeypatch.setattr(mod, "_has_module",
                        lambda name: name != "torch")
    available, reason = mod.local_understanding_availability()
    assert available is False
    assert "torch" in reason


def test_reports_available_when_all_present(monkeypatch):
    import scam.l3_availability as mod
    monkeypatch.setattr(mod, "_has_module", lambda name: True)
    available, reason = mod.local_understanding_availability()
    assert available is True
    assert reason == ""


def test_probe_does_not_import_heavy_modules(monkeypatch):
    """探测只能做模块定位，不能真导入——导入 torch 要数秒，
    会把启动拖慢到用户以为卡死。"""
    import scam.l3_availability as mod
    calls = []
    monkeypatch.setattr(
        mod.importlib.util, "find_spec",
        lambda name: calls.append(name) or object())
    mod.local_understanding_availability()
    assert set(calls) == set(REQUIRED_MODULES)


# -- 装配层：不可用时不得继续构建本地后端 ------------------------------
def test_local_backend_refused_when_unavailable(monkeypatch, capsys):
    from scam import win11_convergence

    monkeypatch.setattr(
        "scam.l3_availability.local_understanding_availability",
        lambda: (False, "缺少 transformers、torch"))
    backend = win11_convergence._build_local_backend({"model_path": "m"})
    assert backend is None
    out = capsys.readouterr().out
    assert "本地理解不可用" in out
    assert "缺少 transformers" in out


# -- 接口层：配置视图要暴露同一结论 -----------------------------------
def test_api_config_exposes_availability(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    from scam.server import WorkbenchServer, WorkbenchState
    cfg = tmp_path / "venue.json"
    cfg.write_text(json.dumps({"version": "0.3", "cameras": [{
        "id": "c", "enabled": True, "source": "rtsp://a:b@1.1.1.1:554/x",
        "source_kind": "rtsp", "detector": {"engine": "none"},
        "zones": []}], "l3": {"enabled": False}}), encoding="utf-8")
    state = WorkbenchState(str(tmp_path / "scam.db"), config_path=str(cfg))
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://%s:%d" % server.server_address[:2]
    try:
        with urllib.request.urlopen(base + "/api/config", timeout=10) as r:
            body = json.loads(r.read())
        assert "local_understanding" in body
        assert "available" in body["local_understanding"]
    finally:
        server.shutdown()
        server.server_close()


def test_settings_page_surfaces_local_availability():
    """旧单页退场，等价约束落在设置页「本地模型」选项卡与 /api/config 契约。

    后端在 ``/api/config`` 的 ``local_understanding`` 里给出可用性结论
    （契约见本文件 ``test_api_config_exposes_availability``）；设置页不自己
    猜测，而是读这个结论决定显示「可用」还是「当前不可用：缺少运行组件」。

    同一页只保留**一处**「本地模型」区块：可用性由上方选项卡给出，底部只留
    一句说明加一个指向模型管理页的链接。此前底部还有一整块重复状态标签，
    同一页两种说法；这条断言改为锁"不重复"，而不是锁"两处都有"。
    """
    from tests.ui_assets import copy_flat, read_ui_js

    page = read_ui_js("pages/settings.js")
    api = read_ui_js("api.js")
    copy = copy_flat()
    # 可用性来自后端，不是写死的结论。
    assert "local_understanding" in page
    assert "localState.available" in page
    assert "t('settings.optionLocalUnavailable')" in page
    assert "t('settings.optionLocalAvailable')" in page
    # 本地模型的说明与"已发现模型"入口改用新版文案键（重构后改名）：
    # 语义不变——可用性仍来自后端，页面仍给出去模型管理页的入口。
    assert "t('settings.localModelPathHint')" in page
    assert "t('settings.localModelDiscovered')" in page
    assert "t('settings.localModelsTitle')" not in page
    assert "t('settings.localModelsEmpty')" not in page
    assert "api.saveConfig({ l3 })" in page
    assert "saveConfig: (body) => request('/api/config', { method: 'POST', body })" in api
    assert copy["settings.localModelsHint"] == "模型只在本机运行，不会上传画面。"
    assert copy["settings.optionLocalUnavailable"] == "当前不可用：缺少运行组件"
