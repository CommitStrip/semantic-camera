"""目录型 VLM 拉取的 Hugging Face 缓存落点合同（Linux 缓存不落家目录）。

`scam/model_fetch.pull` 对目录型 VLM 走 ``snapshot_download``：不显式给
``cache_dir`` 时，上游会把缓存默认解析到 ``~/.cache/huggingface``，把与
部署工作目录无关的家目录写进产品数据链。合同：Linux 未设覆盖性环境变量
时缓存只落 ``models_root()/hf-cache``（落点由 WorkingDirectory 决定）；
调用方显式设置了 HF 缓存环境变量时不悄悄改写其落点。

不联网、不需要 huggingface_hub：注入假 ``snapshot_download`` 捕获调用
约定，并按上游常量语义模拟缓存根解析（HF_HUB_CACHE / HUGGINGFACE_HUB_CACHE
优先，其次 HF_HOME/hub，再次 XDG_CACHE_HOME，缺省 ~/.cache/huggingface）。
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

from scam import model_fetch, model_registry

#: 目录型条目（hf_repo 拉整套快照，无单文件 url/hf_file）。
VLM = "internvl-1b"

#: 一旦显式设置，HF 缓存落点由调用方决定，我们不再注入默认缓存目录。
_CACHE_ENV = ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME",
              "XDG_CACHE_HOME")


def _default_cache_root():
    """按 huggingface_hub 常量语义模拟缓存根解析（仅测试用）。"""
    explicit = os.environ.get("HF_HUB_CACHE") or os.environ.get(
        "HUGGINGFACE_HUB_CACHE")
    if explicit:
        return Path(explicit)
    hf_home = os.environ.get("HF_HOME")
    if hf_home:
        return Path(hf_home) / "hub"
    if os.environ.get("XDG_CACHE_HOME"):
        return Path(os.environ["XDG_CACHE_HOME"]) / "huggingface" / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """缓存与模型根环境变量一律先清空，判定不依赖本机环境。"""
    for name in _CACHE_ENV + ("HF_TOKEN", "HF_HUB_OFFLINE",
                              "SEMANTIC_CAMERA_MODELS"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def fake_hub(monkeypatch):
    """假 huggingface_hub：记录调用约定，并按语义写缓存标记文件。"""
    hub = types.ModuleType("huggingface_hub")
    calls = []

    def fake_snapshot_download(**kwargs):
        calls.append(dict(kwargs))
        given = kwargs.get("cache_dir")
        cache_root = Path(given) if given else _default_cache_root()
        marker = cache_root / "cached-by-fake.bin"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_bytes(b"cache")
        target = Path(kwargs["local_dir"])
        target.mkdir(parents=True, exist_ok=True)
        (target / "weights.bin").write_bytes(b"w" * 1_200_000)
        return str(target)

    hub.snapshot_download = fake_snapshot_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    # 本箱缺 transformers/torch：依赖预检不属本刀合同，桩成齐全以到达
    # snapshot_download 调用点。
    monkeypatch.setattr(model_registry, "missing_requirements",
                        lambda name: [])
    hub.calls = calls
    return hub


def _pull(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    return home, model_fetch.pull(VLM)


# -- Linux 默认：缓存落 models_root() 之下 --------------------------------
def test_linux_default_cache_under_models_root(fake_hub, monkeypatch,
                                               tmp_path):
    """未设覆盖变量：cache_dir 必须是工作目录下 models/hf-cache。"""
    home, _ = _pull(monkeypatch, tmp_path)
    call = fake_hub.calls[0]
    assert call["cache_dir"] is not None
    assert Path(call["cache_dir"]).resolve() == (
        tmp_path / "models" / "hf-cache").resolve(), "落点由 WorkingDirectory 决定"
    assert (tmp_path / "models" / "hf-cache"
            / "cached-by-fake.bin").is_file()


def test_linux_pull_writes_nothing_under_injected_home(fake_hub, monkeypatch,
                                                       tmp_path):
    """隔离运行不得在注入的 $HOME/.cache/huggingface 或
    $HOME/.local/share/semantic-camera 写入任何缓存文件。"""
    home, _ = _pull(monkeypatch, tmp_path)
    (home / ".cache").mkdir(parents=True)
    (home / ".local" / "share").mkdir(parents=True)
    before = sorted(str(p) for p in home.rglob("*"))
    _ = model_fetch.pull(VLM)
    assert not (home / ".cache" / "huggingface").exists()
    assert not (home / ".local" / "share" / "semantic-camera").exists()
    assert sorted(str(p) for p in home.rglob("*")) == before, "家目录零写入"


def test_semantic_camera_models_override_carries_cache(fake_hub, monkeypatch,
                                                       tmp_path):
    """SEMANTIC_CAMERA_MODELS 指到大盘时，缓存跟着 models_root() 走。"""
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path / "custom"))
    home, _ = _pull(monkeypatch, tmp_path)
    call = fake_hub.calls[0]
    assert Path(call["cache_dir"]) == tmp_path / "custom" / "hf-cache"
    assert not (home / ".cache" / "huggingface").exists()


def test_hf_cache_dir_helper_shapes(monkeypatch, tmp_path):
    """辅助函数本身：相对默认 / 覆盖优先 / 显式变量返回 None。"""
    monkeypatch.chdir(tmp_path)
    assert model_fetch.hf_cache_dir() == Path("models") / "hf-cache"
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path / "custom"))
    assert model_fetch.hf_cache_dir() == tmp_path / "custom" / "hf-cache"
    monkeypatch.delenv("SEMANTIC_CAMERA_MODELS")
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))
    assert model_fetch.hf_cache_dir() is None


# -- 显式覆盖：不悄悄改掉调用方指定的落点 ---------------------------------
def test_explicit_hf_home_respected(fake_hub, monkeypatch, tmp_path):
    """HF_HOME 显式设置时缓存由它决定，models_root() 下不另建缓存目录。"""
    monkeypatch.setenv("HF_HOME", str(tmp_path / "explicit-hf"))
    home, _ = _pull(monkeypatch, tmp_path)
    call = fake_hub.calls[0]
    assert call["cache_dir"] is None
    assert (tmp_path / "explicit-hf" / "hub"
            / "cached-by-fake.bin").is_file()
    assert not (tmp_path / "models" / "hf-cache").exists()
    assert not (home / ".cache" / "huggingface").exists()


@pytest.mark.parametrize("var", ["HUGGINGFACE_HUB_CACHE", "HF_HUB_CACHE"])
def test_explicit_hub_cache_env_respected(fake_hub, monkeypatch, tmp_path,
                                          var):
    """直接指定缓存目录的环境变量同样优先，不被默认注入改写。"""
    monkeypatch.setenv(var, str(tmp_path / "hub-cache"))
    home, _ = _pull(monkeypatch, tmp_path)
    assert fake_hub.calls[0]["cache_dir"] is None
    assert (tmp_path / "hub-cache" / "cached-by-fake.bin").is_file()
    assert not (home / ".cache" / "huggingface").exists()


def test_explicit_xdg_cache_home_respected(fake_hub, monkeypatch, tmp_path):
    """XDG_CACHE_HOME 显式设置时上游默认解析跟随它，也不注入。"""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    home, _ = _pull(monkeypatch, tmp_path)
    assert fake_hub.calls[0]["cache_dir"] is None
    assert (tmp_path / "xdg" / "huggingface" / "hub"
            / "cached-by-fake.bin").is_file()
    assert not (home / ".cache" / "huggingface").exists()



