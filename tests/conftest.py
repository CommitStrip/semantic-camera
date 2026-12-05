# -*- coding: utf-8 -*-
"""共享测试夹具。

`browser` 只给真正需要浏览器的用例用：Playwright 不在时就跳过（不失败），
优先用仓库已验证过的本机 Chromium，其次系统安装的 Chrome / Edge。
没有它时导入即报错，会让整批用例在建收集阶段失败——所以集中放在这里，
而不是某个测试模块里互相 import。
"""

from __future__ import annotations

import os
from pathlib import Path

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
        candidates = list(
            (Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright")
            .glob("chromium-*/chrome-win64/chrome.exe"))
        options = ({"executable_path": str(sorted(candidates)[-1])}
                   if candidates else {})
        installed_chrome = (Path(os.environ.get("PROGRAMFILES", ""))
                            / "Google/Chrome/Application/chrome.exe")
        if not candidates and installed_chrome.is_file():
            options = {"executable_path": str(installed_chrome)}
        # 依次尝试：仓库自带的 Chromium / 系统 Chrome → 本机 Edge → 本机 Chrome。
        # 本机只装了 Edge 时也能跑真实浏览器用例，而不是一律 skip。
        attempts = [options] if options else [{}]
        attempts.extend([{"channel": "msedge"}, {"channel": "chrome"}])
        instance = None
        failures = []
        for kwargs in attempts:
            try:
                instance = playwright.chromium.launch(headless=True, **kwargs)
                break
            except Exception as error:      # noqa: BLE001
                failures.append(f"{kwargs or 'bundled'}={type(error).__name__}")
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
def _isolate_appdata(tmp_path_factory, monkeypatch):
    """隔离测试期间的 LOCALAPPDATA / APPDATA，防止任何测试触碰真实用户目录。"""
    # Keep application state outside tmp_path: some evidence tests require that
    # directory to contain exclusively validated archive files.
    appdata_root = tmp_path_factory.mktemp('isolated-appdata')
    local_dir = appdata_root / "local"
    roaming_dir = appdata_root / "roaming"
    local_dir.mkdir(parents=True, exist_ok=True)
    roaming_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local_dir))
    monkeypatch.setenv("APPDATA", str(roaming_dir))

# 测试期间禁止弹出用户的真实浏览器
os.environ.setdefault("SCAM_NO_BROWSER", "1")
