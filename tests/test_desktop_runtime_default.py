"""桌面壳默认走收敛主链，并透传停机与生命周期参数。"""

from __future__ import annotations

import json

import scam.win11_desktop as desktop


def test_default_runtime_is_convergence_main(monkeypatch, tmp_path):
    """不显式传 runtime_main 时，必须走 win11_convergence.main（不是 nvr）。"""
    import scam.win11_convergence as conv

    seen = {}

    def fake_main(argv, *, edition=None, stop_event=None,
                  lifecycle_hook=None):
        seen["argv"] = list(argv)
        seen["edition"] = edition
        seen["stop_event"] = stop_event
        seen["lifecycle_hook"] = lifecycle_hook
        return 0

    monkeypatch.setattr(conv, "main", fake_main)
    config = tmp_path / "venue.json"
    config.write_text(json.dumps({"version": "0.3", "cameras": []}),
                      encoding="utf-8")
    code = desktop.desktop_main(
        ["--config", str(config), "--host", "127.0.0.1", "--port", "8699"],
        stdin=None)
    assert code == 0
    assert seen["stop_event"] is not None
    assert callable(seen["lifecycle_hook"])


def test_explicit_runtime_main_still_wins(monkeypatch, tmp_path):
    seen = {}

    def fake(argv, *, edition=None, stop_event=None, lifecycle_hook=None):
        seen["called"] = True
        return 0

    config = tmp_path / "venue.json"
    config.write_text(json.dumps({"version": "0.3", "cameras": []}),
                      encoding="utf-8")
    desktop.desktop_main(
        ["--config", str(config), "--host", "127.0.0.1", "--port", "8698"],
        runtime_main=fake, stdin=None)
    assert seen.get("called") is True


def test_convergence_main_accepts_desktop_signature():
    """收敛入口必须接受壳传入的三个关键字参数，否则壳启动即崩。"""
    import inspect

    import scam.win11_convergence as conv

    parameters = inspect.signature(conv.main).parameters
    for name in ("edition", "stop_event", "lifecycle_hook"):
        assert name in parameters, name
        assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
