# -*- coding: utf-8 -*-
"""Linux 默认密钥落点合同：由 WorkingDirectory 决定，与 ./storage/ 同根。

- Linux 默认密钥文件是工作目录下的 `storage/secrets.json`，与已接受存储
  合同同根（events-v3.db / environment-baseline.db / scam.db 同在 ./storage/）。
- 默认链不得把密钥写进任何用户家目录。
- 历史 DPAPI 密文条目（`dpapi:` 前缀）在本机不可解密：读取时按不可用
  **丢弃**，绝不当明文返回。
"""

import json
import os
from pathlib import Path

import pytest

from scam.secrets import (
    _secrets_dir,
    delete_secret,
    get_secret,
    has_secret,
    list_secret_refs,
    secrets_path,
    set_secret,
)


def test_linux_default_secrets_dir_is_working_dir_storage(monkeypatch, tmp_path):
    """裸环境（无平台覆盖变量）下，默认密钥目录是工作目录下的 storage/。"""
    monkeypatch.chdir(tmp_path)
    assert _secrets_dir() == Path("storage")
    assert secrets_path() == Path("storage") / "secrets.json"
    # 相对 POSIX 路径，由服务 WorkingDirectory 决定实际落点。
    assert not os.path.isabs(str(secrets_path()))


def test_linux_default_path_stays_out_of_user_home(monkeypatch, tmp_path):
    """默认密钥路径不得落在用户家目录下。"""
    monkeypatch.chdir(tmp_path)
    assert not str(secrets_path()).startswith(str(Path.home()))


def test_linux_default_write_stays_out_of_home(monkeypatch, tmp_path):
    """隔离写入：secrets.json 落 ./storage/，$HOME 下无文件。"""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.chdir(tmp_path)

    assert set_secret("cloud-default", "sk-isolation-1234567890") is True
    assert (tmp_path / "storage" / "secrets.json").is_file()
    leaked = fake_home / ".local" / "share" / "semantic-camera" / "secrets.json"
    assert not leaked.exists(), "Linux 默认链不得把 secrets.json 写进家目录"

    # POSIX 权限收紧合同保持：0600。
    mode = (tmp_path / "storage" / "secrets.json").stat().st_mode & 0o777
    assert mode == 0o600

    assert get_secret("cloud-default") == "sk-isolation-1234567890"
    assert delete_secret("cloud-default") is True
    assert get_secret("cloud-default") is None


def test_legacy_dpapi_ciphertext_entries_are_discarded_not_returned(
        monkeypatch, tmp_path):
    """历史 DPAPI 密文（dpapi: 前缀）不可解密：按不可用丢弃，绝不当明文返回。"""
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "storage" / "secrets.json"
    path.parent.mkdir()
    path.write_text(json.dumps({
        "legacy-dpapi": "dpapi:AAAAQmFkQ2lwaGVydGV4dA==",
        "cloud-default": "sk-live-1234567890",
    }, ensure_ascii=False), encoding="utf-8")

    # 带前缀的密文条目：读取一律不可用，不得把密文当明文带出。
    assert get_secret("legacy-dpapi") is None
    assert has_secret("legacy-dpapi") is False
    assert "legacy-dpapi" not in list_secret_refs()

    # 同文件里的正常明文条目不受影响。
    assert list_secret_refs() == ["cloud-default"]
    assert get_secret("cloud-default") == "sk-live-1234567890"
