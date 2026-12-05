# -*- coding: utf-8 -*-
"""密钥存储 DPAPI 加密、旧明文自动迁移与测试环境隔离验证。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import pytest

from scam.secrets import (
    delete_secret,
    get_secret,
    has_secret,
    list_secret_refs,
    secrets_path,
    set_secret,
)


def test_conftest_redirects_appdata_to_tmp(tmp_path):
    """autouse fixture 必须把 LOCALAPPDATA 与 APPDATA 指向临时目录。"""
    local_app = os.environ.get("LOCALAPPDATA", "")
    roaming_app = os.environ.get("APPDATA", "")
    assert local_app and roaming_app
    # 绝不能指向真实用户的 AppData\Local 或 AppData\Roaming
    real_home = str(Path.home()).lower()
    assert not local_app.lower().startswith(
        os.path.join(real_home, "appdata", "local").lower()
    ) or "pytest" in local_app.lower() or str(tmp_path.parent).lower() in local_app.lower()
    assert Path(local_app).is_dir()
    assert Path(roaming_app).is_dir()


@pytest.mark.skipif(os.name != 'nt', reason='native Windows DPAPI')
def test_set_secret_encrypts_with_dpapi_on_disk(tmp_path, monkeypatch):
    """写入密钥后，磁盘文件不得出现明文，且能用 DPAPI 正常解密读回。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    secret_val = "sk-test-dpapi-secret-987654"
    assert set_secret("cloud-front", secret_val) is True
    path = secrets_path()
    assert path.is_file()
    raw_text = path.read_text(encoding="utf-8")
    assert secret_val not in raw_text, "磁盘 JSON 中绝不能包含明文密钥"
    raw_obj = json.loads(raw_text)
    stored = raw_obj["cloud-front"]
    assert isinstance(stored, str) and stored.startswith("dpapi:")
    assert get_secret("cloud-front") == secret_val
    assert has_secret("cloud-front") is True
    assert list_secret_refs() == ["cloud-front"]
    assert delete_secret("cloud-front") is True
    assert get_secret("cloud-front") is None


@pytest.mark.skipif(os.name != 'nt', reason='native Windows DPAPI')
def test_legacy_plaintext_secret_migrated_to_dpapi_on_read(tmp_path, monkeypatch):
    """读取旧版明文 secrets.json 时兼容返回明文，并自动迁移落盘为 DPAPI 密文。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    path = secrets_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    plain_val = "sk-legacy-plaintext-key-112233"
    path.write_text(
        json.dumps({"cloud-cam1": plain_val}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    # 首次读取：兼容返回旧明文
    assert get_secret("cloud-cam1") == plain_val
    # 磁盘文件已自动迁移为 DPAPI 密文
    migrated_text = path.read_text(encoding="utf-8")
    assert plain_val not in migrated_text, "读取后旧明文应自动迁移为密文"
    migrated_obj = json.loads(migrated_text)
    assert migrated_obj["cloud-cam1"].startswith("dpapi:")
    # 再次读取依然能解密拿到原值
    assert get_secret("cloud-cam1") == plain_val
