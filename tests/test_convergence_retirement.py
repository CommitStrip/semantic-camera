"""默认入口退役旧理解链的回归：默认不可达，--legacy 才可达。"""

from __future__ import annotations

import scam.win11 as win11


def test_default_runtime_is_convergence_not_legacy():
    assert win11.run_runtime.__module__ == "scam.win11_convergence"
    assert win11.run_runtime.__name__ == "main"


def test_legacy_runtime_still_points_to_nvr_for_explicit_opt_in():
    assert win11.legacy_runtime.__module__ == "scam.nvr"
    assert win11.legacy_runtime is not win11.run_runtime


def test_legacy_flag_routes_to_legacy_runtime(monkeypatch, tmp_path):
    config = tmp_path / "cameras.json"
    config.write_text('{"version":"0.3","cameras":[]}', encoding="utf-8")
    seen = {}

    def fake_legacy(argv, *, edition=None):
        seen["edition"] = edition
        return 0

    def forbidden_convergence(argv, *, edition=None):
        raise AssertionError("--legacy 不得进入收敛链")

    monkeypatch.setattr(win11, "legacy_runtime", fake_legacy)
    monkeypatch.setattr(win11, "run_runtime", forbidden_convergence)
    assert win11.main(["--config", str(config), "--legacy"]) == 0
    assert seen["edition"] == "win11"


def test_convergence_module_does_not_import_semantic_updater():
    import inspect

    import scam.win11_convergence as conv

    source = inspect.getsource(conv)
    # 说明文字可以提到旧链；真正要禁止的是导入/构造旧链。
    assert "from .semantic_updater" not in source
    assert "import semantic_updater" not in source
    assert "SemanticUpdater(" not in source


def test_default_entry_passes_edition_to_injected_runtime(monkeypatch, tmp_path):
    config = tmp_path / "cameras.json"
    config.write_text('{"version":"0.3","cameras":[]}', encoding="utf-8")
    seen = {}

    def fake(argv, *, edition=None):
        seen["edition"] = edition
        return 0

    monkeypatch.setattr(win11, "run_runtime", fake)
    assert win11.main(["--config", str(config)]) == 0
    assert seen["edition"] == "win11"
