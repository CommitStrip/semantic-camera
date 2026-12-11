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


def test_conftest_isolates_user_dirs_to_tmp(tmp_path_factory):
    """autouse fixture 必须把 HOME 与 XDG 用户目录指向 pytest 临时目录。"""
    home = os.environ.get("HOME", "")
    cache = os.environ.get("XDG_CACHE_HOME", "")
    data = os.environ.get("XDG_DATA_HOME", "")
    assert home and cache and data
    # 全部落在 pytest 临时根之下：绝不触碰真实用户家目录
    base = str(tmp_path_factory.getbasetemp())
    for candidate in (home, cache, data):
        assert candidate.startswith(base), candidate
        assert Path(candidate).is_dir()
