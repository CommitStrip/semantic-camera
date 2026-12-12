"""model_fetch 下载边缘事实锁（A 线）——只证明事实，不改任何生产文件。

本文件锁住 ``scam/model_fetch`` 两条下载边缘的既有事实。全部为源级/桩级
证明：不联网、不安装包、不跑真实下载、不改 scam/ 与既有 tests/ 下任何文件。

事实 1：``_download_single``（单文件检测器下载）走标准库 urllib 直下到
target、冻结 SHA-256 校验，**不经过任何 HF 缓存调用**。用源级事实锁证明
（forbidden-string 源扫描，参照 tests/test_l3_backend.py 的先例）。

事实 2：``check_source`` 对目录型条目（hf_repo 分支，无 "url" 字段）走
``HfApi().model_info(repo)`` 只读元数据——Linux 默认下不往 $HOME 写任何
文件。用假 ``huggingface_hub`` 模块（types.ModuleType）桩证明。

不测项（刻意排除）：url 分支的 check_source（那会 urlopen 真联网）；
``pull`` 的缓存落点合同（已由 tests/test_model_fetch_cache_dir.py 锁定）。
"""

from __future__ import annotations

import inspect
import sys
import types
from pathlib import Path

import pytest

from scam import model_fetch, model_registry

#: 目录型条目（hf_repo 分支，无 "url" 字段）：check_source 走只读元数据。
_HF_ENTRIES = ("internvl-1b", "relsgg-vits16plus")

#: _download_single 源码里不得出现的 HF 仓库/缓存调用痕迹。
_FORBIDDEN = ("snapshot_download", "hf_hub_download", "huggingface",
              "cache_dir")

#: 一旦显式设置即覆盖缓存落点/模型根的变量；一律先清空以隔离本机环境。
_CACHE_ENV = ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME",
              "XDG_CACHE_HOME")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """缓存与模型根环境变量一律先清空，判定不依赖本机环境。"""
    for name in _CACHE_ENV + ("HF_TOKEN", "HF_HUB_OFFLINE",
                              "SEMANTIC_CAMERA_MODELS"):
        monkeypatch.delenv(name, raising=False)


# -- 事实 1：_download_single 不经任何 HF 缓存/仓库调用 --------------------
def test_download_single_source_has_no_hf_cache_or_hub_calls():
    """源级事实锁：单文件下载只用标准库 urllib 直下 + 冻结 SHA-256 校验。

    不得出现 snapshot_download / hf_hub_download / huggingface / cache_dir
    任何一处；正面同样锁死它确实是"标准库直下、内容哈希比对、原子落位"。
    """
    src = inspect.getsource(model_fetch._download_single)
    for forbidden in _FORBIDDEN:
        assert forbidden not in src, (
            "_download_single 源码不得出现 %s（它不经 HF 缓存/仓库调用）"
            % (forbidden,))
    # 正面事实：标准库请求直下到 target 旁的临时 .part，校验通过才改名。
    assert "urllib.request.Request" in src
    assert "urllib.request.urlopen" in src
    assert "_sha256_file(partial)" in src
    assert "expected.lower()" in src, "对冻结哈希做内容比对"
    assert "os.replace(partial, target)" in src


# -- 事实 2：check_source 的 hf_repo 分支只读元数据，HOME 零写入 -----------
@pytest.fixture
def fake_hub(monkeypatch):
    """假 huggingface_hub：只提供 HfApi，记录 model_info 调用，不写盘。"""
    hub = types.ModuleType("huggingface_hub")
    calls = []

    class FakeHfApi:
        def model_info(self, repo):
            calls.append(repo)
            return types.SimpleNamespace(
                sha="ab" * 20, lastModified="2026-01-01T00:00:00Z")

    hub.HfApi = FakeHfApi
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    hub.calls = calls
    return hub


@pytest.mark.parametrize("name", _HF_ENTRIES)
def test_check_source_hf_branch_reads_metadata_without_home_writes(
        fake_hub, monkeypatch, tmp_path, name):
    """目录型条目 check_source：元数据 dict + 假 HfApi 恰调一次 + HOME 零新建。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)

    result = model_fetch.check_source(name)

    expected_repo = model_registry.entry(name)["hf_repo"]
    assert set(result) == {"name", "repo", "sha", "last_modified"}
    assert result["name"] == name
    assert result["repo"] == expected_repo
    assert result["sha"] == "ab" * 20
    assert result["last_modified"] == "2026-01-01T00:00:00Z"
    assert fake_hub.calls == [expected_repo], "HfApi 恰好调用一次且 repo 正确"
    assert list(Path(home).rglob("*")) == [], "Linux 默认下 HOME 零新建"
