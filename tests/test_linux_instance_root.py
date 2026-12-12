# -*- coding: utf-8 -*-
"""Linux 无 --db 时 entry_root 回退到工作目录，不落用户数据目录。

2026-11-30 instance-root 刀：
- `entry_root(argv)` 无 `--db` 时原先回退 `app_data_dir()`——Linux 上即
  `~/.local/share/semantic-camera`，是用户目录同类落点，Linux 默认链
  （`server.py` 等仍会调用 `single_instance`）不应落在那里。
- Linux 无 `--db` 回退改为工作目录（`"."` 的解析结果，systemd 下由
  `WorkingDirectory` 决定），与已接受的 `./storage/` 存储合同同根。
- `--db` 既有解析规则不变：父目录名为 `storage` 时上溯一级，否则取父目录。
- Linux `single_instance` 保持直通，不落实例锁文件。
"""

import sys
from pathlib import Path

import pytest

from scam.instance_lock import entry_root, single_instance


@pytest.fixture
def user_data_sentinel(monkeypatch, tmp_path):
    """把 app_data_dir 指向哨兵目录：entry_root 一旦落到它即可被察觉。"""
    sentinel = tmp_path / "legacy-user-data" / "semantic-camera"
    monkeypatch.setattr("scam.platform.app_data_dir",
                        lambda name="semantic-camera": str(sentinel))
    return sentinel


def test_linux_no_db_falls_back_to_working_directory(
        monkeypatch, tmp_path, user_data_sentinel):
    """Linux、argv 无 --db：实例根是工作目录，不是 app_data_dir()。"""
    monkeypatch.chdir(tmp_path)
    assert entry_root([]) == tmp_path.resolve()
    assert entry_root([]) != user_data_sentinel.resolve()
    text = str(entry_root([]))
    assert ".local" not in text and "AppData" not in text
    assert entry_root([]).is_absolute()


def test_linux_no_db_sys_argv_path(monkeypatch, tmp_path, user_data_sentinel):
    """argv=None 走 sys.argv 的生产路径（server.py startup_checks 用法）。"""
    monkeypatch.setattr(sys, "argv", ["scam"])
    monkeypatch.chdir(tmp_path)
    assert entry_root(None) == tmp_path.resolve()
    assert entry_root(None) != user_data_sentinel.resolve()


def test_db_storage_parent_rules_unchanged(monkeypatch, tmp_path):
    """--db 的既有规则不变：storage 父目录上溯一级，否则取父目录。"""
    monkeypatch.chdir(tmp_path)
    storage_db = tmp_path / "storage" / "events-v3.db"
    nested = tmp_path / "data" / "events-v3.db"
    assert entry_root(["--db", "./storage/events-v3.db"]) == tmp_path.resolve()
    assert entry_root(["--db", "storage/events-v3.db"]) == tmp_path.resolve()
    assert entry_root(["--db", str(storage_db)]) == tmp_path.resolve()
    assert entry_root(["--db=" + str(storage_db)]) == tmp_path.resolve()
    assert entry_root(["--db", str(nested)]) == nested.parent.resolve()


def test_linux_single_instance_still_passes_through(
        monkeypatch, tmp_path, user_data_sentinel):
    """Linux single_instance 直通：不落实例锁文件。"""
    monkeypatch.setattr(sys, "argv", ["scam"])
    monkeypatch.chdir(tmp_path)

    @single_instance
    def _entry(argv=None):
        return ("entered", list(argv or []))

    assert _entry([]) == ("entered", [])
    assert not (tmp_path / "storage" / ".instance.lock").exists()
    assert not (user_data_sentinel / "storage" / ".instance.lock").exists()
