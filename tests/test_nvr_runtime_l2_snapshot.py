# -*- coding: utf-8 -*-
"""缺口 2：``nvr_runtime._l2_local_snapshot_exists`` 的 HF 缓存落点桩测试。

登记事实：``_l2_local_snapshot_exists`` 迁入 ``scam/nvr_runtime.py`` 后仍无
生产调用方，未接入装配（如实登记）。本文件只锁它的对外契约，不把它接线进
装配路径。

被锁合同（scam/nvr_runtime.py）：

- Linux、且 ``HF_HOME`` / ``HUGGINGFACE_HUB_CACHE`` / ``HF_HUB_CACHE`` /
  ``XDG_CACHE_HOME`` 四个覆盖变量都未设置时，传给
  ``try_to_load_from_cache`` 的 ``cache_dir`` resolve 后等于
  ``<cwd>/models/hf-cache``（复用 ``scam.model_fetch.hf_cache_dir``）；
- 任一覆盖变量已设置时 ``cache_dir is None``（落点交给上游默认解析，
  不悄悄改掉用户显式指定的缓存位置）；
- 缺 ``huggingface_hub`` 时函数返回 ``False``（不抛异常）；
- 注入临时 HOME 全程零新建（查询缓存只是只读探测，不落任何文件）。

证据档位：模块桩测试（不装包、不联网、不建真实缓存）。
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

import scam.nvr_runtime as nvr_runtime

#: 会改写 HF 缓存落点的覆盖变量（与 scam/model_fetch.py _HF_CACHE_ENV 一致）。
_HF_CACHE_ENV_VARS = (
    "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME", "XDG_CACHE_HOME")

#: 会把缓存/数据落到 HOME 的环境变量：隔离期间一律清空。
_HOME_LEAKING_ENV_VARS = _HF_CACHE_ENV_VARS + (
    "LOCALAPPDATA", "SEMANTIC_CAMERA_MODELS")


class _HubRecorder:
    """假 huggingface_hub：只记录 try_to_load_from_cache 收到的 kwargs。"""

    def __init__(self):
        self.calls = []

    def install(self, monkeypatch):
        recorder = self

        def _stub(repo_id, filename, **kwargs):
            recorder.calls.append(
                {"repo_id": repo_id, "filename": filename, **kwargs})
            return None  # 桩固定返回“未命中”

        hub = types.ModuleType("huggingface_hub")
        hub.try_to_load_from_cache = _stub
        monkeypatch.setitem(sys.modules, "huggingface_hub", hub)


@pytest.fixture(autouse=True)
def _snapshot_home_sandbox(tmp_path, monkeypatch):
    """注入 HOME → tmp_path/home，chdir(tmp_path)，清空会碰 HOME 的变量。

    与下载边界隔离测试同一手法：显式删除会碰用户目录的历史变量（conftest 的
    ``_isolate_user_home`` 已把它指向隔离目录），让所有落点只由注入 HOME 与
    工作目录决定。返回注入 HOME 与工作目录。
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in _HOME_LEAKING_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    return types.SimpleNamespace(home=home, workdir=tmp_path)


def _assert_home_untouched(sandbox):
    """注入 HOME 下零新建（rglob 含点文件；目录也算）。"""
    assert sorted(str(p.relative_to(sandbox.home))
                  for p in sandbox.home.rglob("*")) == []


def test_cache_dir_resolves_to_models_hf_cache_without_overrides(
        tmp_path, monkeypatch, _snapshot_home_sandbox):
    """Linux 无覆盖变量：cache_dir resolve 后 == <cwd>/models/hf-cache。"""
    recorder = _HubRecorder()
    recorder.install(monkeypatch)

    result = nvr_runtime._l2_local_snapshot_exists("maelic/relsgg-vits16plus")

    # 桩返回“未命中”-> 函数返回 False（对外假值契约不变）。
    assert result is False
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["repo_id"] == "maelic/relsgg-vits16plus"
    assert call["filename"] == "model.pth"
    cache_dir = call["cache_dir"]
    assert cache_dir is not None
    assert Path(cache_dir).resolve() == (
        tmp_path / "models" / "hf-cache").resolve()
    _assert_home_untouched(_snapshot_home_sandbox)


@pytest.mark.parametrize("override_var", _HF_CACHE_ENV_VARS)
def test_cache_dir_is_none_when_any_override_env_set(
        tmp_path, monkeypatch, override_var, _snapshot_home_sandbox):
    """四个覆盖变量任一设置：cache_dir is None（落点由调用方决定）。"""
    monkeypatch.setenv(override_var, str(tmp_path / "custom-hf-cache"))
    recorder = _HubRecorder()
    recorder.install(monkeypatch)

    result = nvr_runtime._l2_local_snapshot_exists("maelic/relsgg-vits16plus")

    assert result is False
    assert len(recorder.calls) == 1
    assert recorder.calls[0]["cache_dir"] is None
    _assert_home_untouched(_snapshot_home_sandbox)


def test_returns_false_without_raising_when_huggingface_hub_missing(
        monkeypatch, _snapshot_home_sandbox):
    """缺 huggingface_hub：返回 False，不抛 ImportError。"""
    # 先摘掉可能存在的条目；再置 None 保证即便环境装了 hub，
    # import 也会立即 ImportError（sys.modules 里为 None 即“禁止导入”）。
    monkeypatch.delitem(sys.modules, "huggingface_hub", raising=False)
    monkeypatch.setitem(sys.modules, "huggingface_hub", None)

    result = nvr_runtime._l2_local_snapshot_exists("maelic/relsgg-vits16plus")

    assert result is False
    _assert_home_untouched(_snapshot_home_sandbox)


def test_lookup_creates_nothing_under_injected_home(
        tmp_path, monkeypatch, _snapshot_home_sandbox):
    """注入临时 HOME 全程零新建：连默认缓存目录也不被创建。"""
    recorder = _HubRecorder()
    recorder.install(monkeypatch)

    assert nvr_runtime._l2_local_snapshot_exists("some/registry") is False
    # 默认落点目录只被解析、不被创建。
    assert not (tmp_path / "models").exists()
    assert not (tmp_path / "storage").exists()
    _assert_home_untouched(_snapshot_home_sandbox)
