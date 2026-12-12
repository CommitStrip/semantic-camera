"""scam.platform.open_in_file_manager 与 scam.ui_api.open_data_dir 合同测试。

所有用例均 monkeypatch subprocess.Popen / shutil.which / 假打开器，绝不真调 xdg-open。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from scam import platform as scam_platform
from scam import ui_api


# ------------------------------------------------ open_in_file_manager 四分支

@pytest.mark.parametrize("env_key,env_val", [
    ("DISPLAY", ":9"),
    ("WAYLAND_DISPLAY", "wayland-0"),
])
def test_open_in_file_manager_ok_with_graphical_session(
        tmp_path, monkeypatch, env_key, env_val):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv(env_key, env_val)

    calls = []
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/xdg-open" if name == "xdg-open" else None)

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(pid=99999)

    monkeypatch.setattr("subprocess.Popen", fake_popen)

    res = scam_platform.open_in_file_manager(tmp_path)
    assert res == {"ok": True, "opener": "xdg-open"}
    assert calls == [
        (["xdg-open", str(tmp_path)], {"start_new_session": True})
    ]


def test_open_in_file_manager_no_display(tmp_path, monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    spawned = []
    monkeypatch.setattr(
        "subprocess.Popen",
        lambda *args, **kwargs: spawned.append((args, kwargs)),
    )

    res = scam_platform.open_in_file_manager(tmp_path)
    assert res == {"ok": False, "reason": "no_display"}
    assert spawned == []


def test_open_in_file_manager_opener_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":9")
    monkeypatch.setattr("shutil.which", lambda _name: None)
    spawned = []
    monkeypatch.setattr(
        "subprocess.Popen",
        lambda *args, **kwargs: spawned.append((args, kwargs)),
    )

    res = scam_platform.open_in_file_manager(tmp_path)
    assert res == {"ok": False, "reason": "opener_missing"}
    assert spawned == []


def test_open_in_file_manager_opener_failed(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":9")
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/xdg-open")

    def failing_popen(_cmd, **_kwargs):
        raise OSError("exec denied")

    monkeypatch.setattr("subprocess.Popen", failing_popen)

    res = scam_platform.open_in_file_manager(tmp_path)
    assert res == {"ok": False, "reason": "opener_failed:OSError"}


# ------------------------------------------------ ui_api.open_data_dir 集成

def test_ui_api_open_data_dir_missing_reports_path_without_opening(
        tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(
        "scam.platform.open_in_file_manager",
        lambda p: opened.append(p) or {"ok": True, "opener": "fake"},
    )

    # convergence_db 未设置
    res_none = ui_api.open_data_dir(SimpleNamespace(convergence_db=None))
    assert res_none == {
        "ok": False,
        "reason": "data_dir_missing",
        "path": None,
    }

    # 数据目录不存在
    missing_dir = tmp_path / "does-not-exist"
    res_missing = ui_api.open_data_dir(
        SimpleNamespace(convergence_db=str(missing_dir / "events-v3.db"))
    )
    assert res_missing == {
        "ok": False,
        "reason": "data_dir_missing",
        "path": str(missing_dir),
    }
    assert opened == []


def test_ui_api_open_data_dir_passes_through_ok_result(tmp_path, monkeypatch):
    data_dir = tmp_path / "storage"
    data_dir.mkdir(parents=True)
    db_path = data_dir / "events-v3.db"
    opened = []

    def fake_opener(path):
        opened.append(path)
        return {"ok": True, "opener": "fake"}

    monkeypatch.setattr("scam.platform.open_in_file_manager", fake_opener)

    res = ui_api.open_data_dir(SimpleNamespace(convergence_db=str(db_path)))
    assert res == {
        "ok": True,
        "opener": "fake",
        "path": str(data_dir),
    }
    assert opened == [str(data_dir)]


def test_ui_api_open_data_dir_without_display_reports_no_display(
        tmp_path, monkeypatch):
    data_dir = tmp_path / "storage"
    data_dir.mkdir(parents=True)
    db_path = data_dir / "events-v3.db"
    spawned = []

    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(
        "subprocess.Popen",
        lambda *args, **kwargs: spawned.append((args, kwargs)),
    )

    res = ui_api.open_data_dir(SimpleNamespace(convergence_db=str(db_path)))
    assert res == {
        "ok": False,
        "reason": "no_display",
        "path": str(data_dir),
    }
    assert spawned == []
