"""加载路径 HF 缓存落点合同：L2 快照定位与 LocalTransformers 与拉取合同对齐。

`model_fetch.pull` 的缓存合同（前刀已接受）：Linux 未设覆盖变量时缓存落
`models_root()/hf-cache`（落点由 WorkingDirectory 决定），显式设置
HF_HUB_CACHE / HUGGINGFACE_HUB_CACHE / HF_HOME / XDG_CACHE_HOME 之一则
不注入。本合同把**加载期**锁到同一落点：

- `p3_l2_relsgg._local_snapshot_path`：``snapshot_download(local_files_only
  =True)`` 必须带上同一 `cache_dir`；
- `models.LocalTransformers._ensure_loaded` / `_load_tokenizer`：仓库 id
  加载时 `from_pretrained` 带同一 `cache_dir`；``model_path`` 已是本地
  目录时不得改写成本地路径去仓库缓存里找（离线本地目录加载原样）。

不联网、不装 huggingface_hub / transformers / torch：注入假模块捕获调用
约定；假 snapshot_download 按上游常量语义模拟缓存根解析与写点，并断言
注入 HOME 零新建零改写。默认增量理解/增强开关不在本合同内、不得改动。
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

from scam import model_fetch, model_registry, models, p3_l2_relsgg

L2_REPO = "maelic/relsgg-vits16plus"
VLM_REPO = "OpenGVLab/InternVL3_5-1B-Instruct"

#: 一旦显式设置，HF 缓存落点由调用方决定，不再注入默认缓存目录。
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
    for name in _CACHE_ENV + ("HF_TOKEN", "HF_HUB_OFFLINE",
                              "SEMANTIC_CAMERA_MODELS",
                              "SCAM_RELSGG_ROOT"):
        monkeypatch.delenv(name, raising=False)


class _FakeTransformers(types.ModuleType):
    """假 transformers + torch + torchvision：捕获 from_pretrained 约定。"""

    def __init__(self):
        super().__init__("transformers")
        self.calls = {"model": [], "tokenizer": []}

        class _FakeModel:
            def eval(self):
                return self

        class _AutoModel:
            @classmethod
            def from_pretrained(cls, path, **kwargs):
                self.calls["model"].append((path, dict(kwargs)))
                return _FakeModel()

        class _AutoTokenizer:
            @classmethod
            def from_pretrained(cls, path, **kwargs):
                self.calls["tokenizer"].append((path, dict(kwargs)))
                return object()

        self.AutoModel = _AutoModel
        self.AutoTokenizer = _AutoTokenizer

        modeling_utils = types.ModuleType("transformers.modeling_utils")

        class PreTrainedModel:
            pass

        modeling_utils.PreTrainedModel = PreTrainedModel
        sys.modules["transformers.modeling_utils"] = modeling_utils

        torch = types.ModuleType("torch")
        torch.float32 = "float32"
        torch.bfloat16 = "bfloat16"
        sys.modules["torch"] = torch

        interp = types.ModuleType("torchvision.transforms.InterpolationMode")
        interp.BICUBIC = "BICUBIC"
        transforms = types.ModuleType("torchvision.transforms")
        transforms.InterpolationMode = interp
        transforms.Compose = lambda steps: ("compose", steps)
        transforms.Lambda = lambda fn: ("lambda", fn)
        transforms.Resize = lambda size, interpolation=None: (
            "resize", size, interpolation)
        transforms.ToTensor = lambda: ("to_tensor",)
        transforms.Normalize = lambda mean, std: ("normalize", mean, std)
        torchvision = types.ModuleType("torchvision")
        torchvision.transforms = transforms
        sys.modules["torchvision"] = torchvision
        sys.modules["torchvision.transforms"] = transforms


@pytest.fixture
def fake_transformers(monkeypatch):
    hub_calls = {"snapshot": []}

    def fake_snapshot_download(repo_id=None, *args, **kwargs):
        hub_calls["snapshot"].append({"repo_id": repo_id, **kwargs})
        # cache_dir 与 HF_HUB_CACHE 同语义：直接就是缓存根（models--* 在其下）；
        # 无注入时按上游常量语义解析（_default_cache_root 已含各分支的 hub 段）。
        cache_root = (Path(kwargs["cache_dir"]) if kwargs.get("cache_dir")
                      else _default_cache_root())
        if kwargs.get("local_files_only"):
            snapshot = cache_root / "models--x" / "snapshots" / "abc"
            snapshot.mkdir(parents=True, exist_ok=True)
            (snapshot / "model.pth").write_bytes(b"c" * 1_200_000)
            return str(snapshot)
        (cache_root / "cached-by-fake.bin").parent.mkdir(
            parents=True, exist_ok=True)
        (cache_root / "cached-by-fake.bin").write_bytes(b"cache")
        return str(Path(kwargs["local_dir"]))

    hub = types.ModuleType("huggingface_hub")
    hub.snapshot_download = fake_snapshot_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)

    fake_tf = _FakeTransformers()
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)
    return fake_tf, hub_calls


def _linux(monkeypatch, tmp_path):
    """Linux 判定 + 注入 HOME + 工作目录切到 tmp；返回注入 HOME 路径。"""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    return home


def _assert_home_untouched(home, before):
    assert sorted(str(p) for p in home.rglob("*")) == before, "家目录零写入"


# -- models.LocalTransformers：仓库 id 加载 -------------------------------
def test_repo_id_load_points_cache_to_models_root(fake_transformers,
                                                  monkeypatch, tmp_path):
    """仓库 id + 未设覆盖变量：from_pretrained 缓存落 models/hf-cache。"""
    home = _linux(monkeypatch, tmp_path)
    provider = models.LocalTransformers(model_path=VLM_REPO)
    provider._ensure_loaded()
    model_calls, tokenizer_calls = fake_transformers[0].calls.values()
    expected = (tmp_path / "models" / "hf-cache").resolve()
    assert model_calls, "AutoModel.from_pretrained 必须被调到"
    assert Path(model_calls[0][1]["cache_dir"]).resolve() == expected, \
        model_calls[0]
    assert Path(tokenizer_calls[0][1]["cache_dir"]).resolve() == expected, \
        tokenizer_calls[0]
    assert model_calls[0][0] == VLM_REPO, "加载主体仍是仓库 id，不得改写"
    _assert_home_untouched(home, [])


@pytest.mark.parametrize("var", ["HF_HOME", "HUGGINGFACE_HUB_CACHE",
                                 "HF_HUB_CACHE", "XDG_CACHE_HOME"])
def test_explicit_override_respected_in_load(fake_transformers, monkeypatch,
                                             tmp_path, var):
    """显式设置任一覆盖变量：加载不注入，不改写调用方落点。"""
    _linux(monkeypatch, tmp_path)
    monkeypatch.setenv(var, str(tmp_path / "explicit"))
    provider = models.LocalTransformers(model_path=VLM_REPO)
    provider._ensure_loaded()
    model_calls, tokenizer_calls = fake_transformers[0].calls.values()
    assert model_calls[0][1]["cache_dir"] is None
    assert tokenizer_calls[0][1]["cache_dir"] is None
    assert not (tmp_path / "models" / "hf-cache").exists()


def test_local_dir_load_not_redirected(fake_transformers, monkeypatch,
                                       tmp_path):
    """model_path 已是本地目录：不改写加载主体、不注入 cache_dir，
    离线本地目录加载原样（不需要仓库缓存）。"""
    home = _linux(monkeypatch, tmp_path)
    local = tmp_path / "local-model"
    local.mkdir()
    (local / "config.json").write_text("{}", encoding="utf-8")
    provider = models.LocalTransformers(model_path=str(local))
    provider._ensure_loaded()
    model_calls, tokenizer_calls = fake_transformers[0].calls.values()
    assert model_calls[0][0] == str(local), "本地目录必须原样进 from_pretrained"
    assert model_calls[0][1]["cache_dir"] is None
    assert tokenizer_calls[0][1]["cache_dir"] is None
    assert not (tmp_path / "models" / "hf-cache").exists(), "不另建缓存目录"
    _assert_home_untouched(home, [])


def test_load_tokenizer_kwargs_keep_fix_and_inject_cache(monkeypatch,
                                                         tmp_path):
    """_load_tokenizer：fix_mistral_regex 开关保留，cache_dir 随路径注入。"""
    calls = []

    class _AutoTokenizer:
        @classmethod
        def from_pretrained(cls, path, **kwargs):
            calls.append((path, dict(kwargs)))
            if "fix_mistral_regex" in kwargs:
                raise TypeError("老版本不认识该开关")
            return object()

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    result = models._load_tokenizer(
        _AutoTokenizer, VLM_REPO,
        cache_dir=str(tmp_path / "models" / "hf-cache"))
    assert result is not None
    assert calls[0][1]["fix_mistral_regex"] is True, "修正开关不得丢失"
    assert calls[1][1]["cache_dir"] == str(
        tmp_path / "models" / "hf-cache"), "退回路径同样带 cache_dir"
    assert sorted(str(p) for p in home.rglob("*")) == []


# -- p3_l2_relsgg：离线快照定位 ------------------------------------------
def test_l2_snapshot_search_uses_models_root_cache(fake_transformers,
                                                   monkeypatch, tmp_path):
    """L2 离线快照定位：snapshot_download 带同一 cache_dir，仍 local_files_only。"""
    home = _linux(monkeypatch, tmp_path)
    local = p3_l2_relsgg._local_snapshot_path(L2_REPO)
    call = fake_transformers[1]["snapshot"][0]
    assert call["local_files_only"] is True, "定位必须保持不联网"
    assert Path(call["cache_dir"]).resolve() == (
        tmp_path / "models" / "hf-cache").resolve()
    assert local is not None and local.endswith("snapshots" + os.sep + "abc")
    _assert_home_untouched(home, [])


def test_l2_snapshot_explicit_override_respected(fake_transformers,
                                                 monkeypatch, tmp_path):
    """显式 HF_HOME：L2 定位不注入，落点由调用方变量决定。"""
    _linux(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_HOME", str(tmp_path / "explicit-hf"))
    local = p3_l2_relsgg._local_snapshot_path(L2_REPO)
    call = fake_transformers[1]["snapshot"][0]
    assert call["cache_dir"] is None
    assert (tmp_path / "explicit-hf" / "hub" / "models--x" / "snapshots"
            / "abc" / "model.pth").is_file()
    assert local is not None


@pytest.mark.parametrize("var", ["HUGGINGFACE_HUB_CACHE", "HF_HUB_CACHE",
                                 "XDG_CACHE_HOME"])
def test_l2_snapshot_other_overrides_respected(fake_transformers,
                                               monkeypatch, tmp_path, var):
    _linux(monkeypatch, tmp_path)
    monkeypatch.setenv(var, str(tmp_path / "explicit"))
    p3_l2_relsgg._local_snapshot_path(L2_REPO)
    assert fake_transformers[1]["snapshot"][0]["cache_dir"] is None


def test_l2_snapshot_missing_hub_returns_none(monkeypatch, tmp_path):
    """无 huggingface_hub：维持既有行为，返回 None（不抛、不写盘）。"""
    monkeypatch.delitem(sys.modules, "huggingface_hub", raising=False)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    assert p3_l2_relsgg._local_snapshot_path(L2_REPO) is None
    assert sorted(str(p) for p in home.rglob("*")) == []


def test_l2_offline_load_end_to_end_uses_models_root_cache(fake_transformers,
                                                           monkeypatch,
                                                           tmp_path):
    """allow_download=False 全链：relsgg 假包 + 假 hub 快照，
    from_checkpoint 拿到 models/hf-cache 下的快照，绝不走 from_pretrained。"""
    home = _linux(monkeypatch, tmp_path)
    root = tmp_path / "relsgg-root"
    pkg = root / "relsgg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        "class RelateAnything:\n"
        "    pretrained_calls = []\n"
        "    checkpoint_calls = []\n"
        "    @classmethod\n"
        "    def from_pretrained(cls, repo_id, **kwargs):\n"
        "        cls.pretrained_calls.append((repo_id, kwargs))\n"
        "        raise AssertionError('禁止下载时不得走 from_pretrained')\n"
        "    @classmethod\n"
        "    def from_checkpoint(cls, ckpt, **kwargs):\n"
        "        cls.checkpoint_calls.append((ckpt, kwargs))\n"
        "        return ('model', str(ckpt))\n",
        encoding="utf-8")
    monkeypatch.setenv("SCAM_RELSGG_ROOT", str(root))
    result = p3_l2_relsgg.load_model(device="cpu", allow_download=False)
    assert result[0] == "model"
    ckpt = Path(result[1]).resolve()
    assert ckpt == (tmp_path / "models" / "hf-cache" / "models--x"
                    / "snapshots" / "abc" / "model.pth").resolve(), ckpt
    call = fake_transformers[1]["snapshot"][0]
    assert Path(call["cache_dir"]).resolve() == (
        tmp_path / "models" / "hf-cache").resolve()
    assert call["local_files_only"] is True
    assert not p3_l2_relsgg._load_relsgg.__name__ == "from_pretrained"
    _assert_home_untouched(home, [])
