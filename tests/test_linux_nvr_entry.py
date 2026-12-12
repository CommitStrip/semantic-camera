"""Linux NVR 入口接线：默认走收敛主链，--legacy 才走旧 nvr.main。

不启动真实相机，不声明质量或真机已验收。
"""

from __future__ import annotations

import sys

import pytest

from scam.editions import LINUX_NVR
from scam.linux_nvr import _has_option, _with_linux_defaults, main
from scam.nvr_runtime import default_event_db


def test_platform_error_allows_this_linux():
    from scam.editions import platform_error
    if not sys.platform.startswith("linux"):
        pytest.skip("本用例核对本箱 Linux 平台检查")
    assert platform_error(LINUX_NVR) is None


def test_defaults_inject_config_and_events_v3_db():
    injected = _with_linux_defaults([])
    assert _has_option(injected, "--config")
    assert _has_option(injected, "--db")
    # 成对出现
    config = injected[injected.index("--config") + 1]
    db = injected[injected.index("--db") + 1]
    assert config == LINUX_NVR.default_config()
    assert db == default_event_db(LINUX_NVR.default_db())
    assert db.endswith("events-v3.db")
    assert "scam.db" not in db


def test_defaults_do_not_override_explicit_paths():
    raw = ["--config", "/tmp/iso-cams.json", "--db", "/tmp/iso-events.db"]
    assert _with_linux_defaults(raw) == raw
    eq = ["--config=/tmp/a.json", "--db=/tmp/b.db", "--port", "9"]
    assert _with_linux_defaults(eq) == eq


def test_default_main_delegates_to_convergence(monkeypatch, tmp_path):
    seen = {}

    def fake_convergence(argv=None, *, edition=None, stop_event=None,
                         lifecycle_hook=None):
        seen["argv"] = list(argv)
        seen["edition"] = edition
        seen["stop_event"] = stop_event
        return 0

    monkeypatch.setattr("scam.nvr_runtime.main", fake_convergence)

    def fail_nvr(*_a, **_k):
        raise AssertionError("默认入口不得调用 nvr.main")

    monkeypatch.setattr("scam.nvr.main", fail_nvr)
    cfg = tmp_path / "cameras.json"
    cfg.write_text("{}", encoding="utf-8")
    db = tmp_path / "events-v3.db"
    rc = main(["--config", str(cfg), "--db", str(db), "--no-workbench"],
              stop_event=__import__("threading").Event())
    assert rc == 0
    assert seen["edition"] == LINUX_NVR.key
    assert "--config" in seen["argv"]
    assert str(cfg) in seen["argv"]
    assert str(db) in seen["argv"]
    assert seen["stop_event"] is not None


def test_legacy_calls_nvr_with_linux_edition_and_strips_flag(monkeypatch):
    seen = {}

    def fake_nvr(argv=None, *, edition=None, stop_event=None,
                 lifecycle_hook=None):
        seen["argv"] = list(argv)
        seen["edition"] = edition
        return 0

    monkeypatch.setattr("scam.nvr.main", fake_nvr)

    def fail_convergence(*_a, **_k):
        raise AssertionError("--legacy 不得再走收敛 main")

    monkeypatch.setattr("scam.nvr_runtime.main", fail_convergence)
    rc = main(["--legacy", "--config", "cameras.json", "--db", "storage/scam.db"])
    assert rc == 0
    assert seen["edition"] == "linux-nvr"
    assert "--legacy" not in seen["argv"]
    assert "--config" in seen["argv"]


def test_platform_mismatch_returns_2_without_starting(monkeypatch):
    monkeypatch.setattr("scam.linux_nvr.platform_error",
                        lambda edition: "Linux NVR 版只能在 Linux 上启动")
    called = {"nvr": False, "conv": False}
    monkeypatch.setattr(
        "scam.nvr.main",
        lambda *a, **k: called.__setitem__("nvr", True) or 0)
    monkeypatch.setattr(
        "scam.nvr_runtime.main",
        lambda *a, **k: called.__setitem__("conv", True) or 0)
    rc = main([])
    assert rc == 2
    assert called == {"nvr": False, "conv": False}
