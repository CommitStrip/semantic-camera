# -*- coding: utf-8 -*-
"""共享测试夹具。

`browser` 只给真正需要浏览器的用例用：Playwright 不在时就跳过（不失败）。
没有它时导入即报错，会让整批用例在建收集阶段失败——所以集中放在这里，
而不是某个测试模块里互相 import。
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture(scope="module")
def browser():
    sync = pytest.importorskip("playwright.sync_api")
    try:
        manager = sync.sync_playwright()
        playwright = manager.start()
    except Exception as error:          # noqa: BLE001
        pytest.skip(f"Playwright 不可用（环境限制）：{error}")
        return
    try:
        # 依次尝试：默认解析的系统 Chromium → 命名通道 Edge → 命名通道 Chrome。
        # 只装其一的环境也能跑真实浏览器用例，而不是一律 skip。
        attempts = [{}, {"channel": "msedge"}, {"channel": "chrome"}]
        instance = None
        failures = []
        for kwargs in attempts:
            try:
                instance = playwright.chromium.launch(headless=True, **kwargs)
                break
            except Exception as error:      # noqa: BLE001
                failures.append(f"{kwargs or 'default'}={type(error).__name__}")
        if instance is None:
            # 受限环境（沙箱禁止命名管道等）启动不了浏览器时跳过，不臆造失败。
            pytest.skip("Installed Chromium unavailable: " + "；".join(failures))
            return
        yield instance
        instance.close()
    finally:
        try:
            playwright.stop()
        except Exception:               # noqa: BLE001
            pass


@pytest.fixture(autouse=True)
def _isolate_user_home(tmp_path_factory, monkeypatch):
    """隔离测试期间的 HOME 与 XDG 用户目录，防止任何测试触碰真实用户目录。"""
    # Keep application state outside tmp_path: some evidence tests require that
    # directory to contain exclusively validated archive files.
    home_root = tmp_path_factory.mktemp("isolated-home")
    home = home_root / "home"
    cache_dir = home_root / "cache"
    data_dir = home_root / "data"
    home.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_dir))
    monkeypatch.setenv("SCAM_NO_WINDOW", "1")


# 测试期间禁止弹出用户的真实浏览器
os.environ.setdefault("SCAM_NO_BROWSER", "1")
