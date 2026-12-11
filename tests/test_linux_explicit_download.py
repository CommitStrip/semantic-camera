"""L2 显式下载分支合同：allow_download=True 也必须自取快照 + 离线同形加载。

此前显式下载直接 `RelateAnything.from_pretrained`：它内部 snapshot_download
不带 cache_dir（违背部署落点合同），且模块注释记录过额外 kw 转发给
from_checkpoint 会 TypeError。本合同锁定新行为：

- 显式下载分支先复用 `_local_snapshot_path` 的本地快照；没有才调
  `snapshot_download(repo_id, cache_dir=hf_cache_dir())`——不加
  `local_files_only`、不加 `ignore_patterns`、不加其他 kwargs；
- 拿到快照目录后与禁止下载路径完全同形：检查 model.pth 后直连
  `from_checkpoint`，**任何路径都不调用 from_pretrained**；
- 缺 huggingface_hub 或下载失败一律抛 L2Unavailable，不外漏 ImportError。

缓存落点与 model_fetch.pull / 离线快照定位同源：Linux 未设覆盖变量时
`models/hf-cache`（相对路径由 cwd 决定，断言必须用 .resolve() 比较）；
显式设置 HF 缓存环境变量之一时不注入（cache_dir=None）。

不联网、不装 huggingface_hub / relsgg / torch：注入假模块捕获调用约定；
假 snapshot_download 按上游 cache_dir 语义模拟建快照，注入 HOME 零新建。
"""

from __future__ import annotations

import importlib
import os
import sys
import types
from pathlib import Path

import pytest

from scam import model_fetch, p3_l2_relsgg

L2_REPO = "maelic/relsgg-vits16plus"

#: 一旦显式设置，HF 缓存落点由调用方决定，不再注入默认缓存目录。
_CACHE_ENV = ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME",
              "XDG_CACHE_HOME")

#: 假 hub 的快照形状（models--<名>/snapshots/<版本>/）。
_SNAPSHOT = Path("models--x") / "snapshots" / "abc"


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
def _clean_env(monkeypatch, tmp_path):
    """清覆盖变量并隔离：Linux 判定、HOME 注入 tmp、工作目录切 tmp。"""
    for name in _CACHE_ENV + ("HF_TOKEN", "HF_HUB_OFFLINE",
                              "SEMANTIC_CAMERA_MODELS",
                              "SCAM_RELSGG_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)


class _FakeHub(types.ModuleType):
    """假 huggingface_hub：按上游 cache_dir 语义建快照并记录每次调用。"""

    def __init__(self):
        super().__init__("huggingface_hub")
        self.calls = []
        self.fail = None

        def snapshot_download(repo_id=None, *args, **kwargs):
            self.calls.append({"repo_id": repo_id, **kwargs})
            if self.fail is not None:
                raise self.fail
            cache_root = (Path(kwargs["cache_dir"]) if kwargs.get("cache_dir")
                          else _default_cache_root())
            snapshot = cache_root / _SNAPSHOT
            if kwargs.get("local_files_only"):
                # 离线定位语义：没有本地快照必须报错（由调用方吞掉）。
                if not (snapshot / "model.pth").is_file():
                    raise RuntimeError("local entry not found: " + str(repo_id))
                return str(snapshot)
            snapshot.mkdir(parents=True, exist_ok=True)
            (snapshot / "model.pth").write_bytes(b"c" * 1_200_000)
            return str(snapshot)

        self.snapshot_download = snapshot_download

    def download_calls(self):
        """只取显式下载调用（离线定位带 local_files_only，不算下载）。"""
        return [call for call in self.calls if not call.get("local_files_only")]


@pytest.fixture
def fake_hub(monkeypatch):
    hub = _FakeHub()
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    return hub


_RELSGG_SOURCE = '''class RelateAnything:
    """假 RelateAnything：记录调用并返回哨兵，绝不真实推理。"""

    pretrained_calls = []
    checkpoint_calls = []

    @classmethod
    def from_pretrained(cls, repo_id, **kwargs):
        cls.pretrained_calls.append((repo_id, dict(kwargs)))
        return ("pretrained", repo_id, dict(kwargs))

    @classmethod
    def from_checkpoint(cls, ckpt, **kwargs):
        cls.checkpoint_calls.append((str(ckpt), dict(kwargs)))
        return ("model", str(ckpt), dict(kwargs))
'''


@pytest.fixture
def fake_relsgg(monkeypatch, tmp_path):
    """SCAM_RELSGG_ROOT 指向 tmp 内建假 relsgg 包；返回 RelateAnything 类。"""
    monkeypatch.delitem(sys.modules, "relsgg", raising=False)
    root = tmp_path / "relsgg-root"
    pkg = root / "relsgg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(_RELSGG_SOURCE, encoding="utf-8")
    monkeypatch.setenv("SCAM_RELSGG_ROOT", str(root))
    # 只对本次导入生效的路径副本：_load_relsgg 再 insert 也只污染副本。
    monkeypatch.setattr(sys, "path", [str(root)] + sys.path)
    importlib.invalidate_caches()
    module = importlib.import_module("relsgg")
    yield module.RelateAnything
    sys.modules.pop("relsgg", None)


def _assert_home_untouched(tmp_path):
    home = tmp_path / "home"
    assert sorted(str(p) for p in home.rglob("*")) == [], "家目录零新建"


# -- 场景 1：Linux 未设覆盖变量 -------------------------------------------
def test_download_targets_models_root_cache(fake_relsgg, fake_hub, tmp_path):
    """未设覆盖变量：cache_dir 解析后 == <cwd>/models/hf-cache，离线同形加载。"""
    result = p3_l2_relsgg.load_model(
        repo_id=L2_REPO, device="cpu",
        predicates=["looking at"], allow_download=True)
    downloads = fake_hub.download_calls()
    assert len(downloads) == 1, fake_hub.calls
    call = downloads[0]
    assert call["repo_id"] == L2_REPO
    assert "local_files_only" not in call, "下载调用不得带 local_files_only"
    assert "ignore_patterns" not in call, "下载调用不得带 ignore_patterns"
    assert Path(call["cache_dir"]).resolve() == (
        tmp_path / "models" / "hf-cache").resolve()
    assert fake_relsgg.pretrained_calls == [], \
        "显式下载分支绝不能走 from_pretrained"
    assert len(fake_relsgg.checkpoint_calls) == 1
    ckpt, kwargs = fake_relsgg.checkpoint_calls[0]
    assert Path(ckpt).resolve() == (tmp_path / "models" / "hf-cache"
                                    / _SNAPSHOT / "model.pth").resolve(), ckpt
    assert kwargs == {"predicates": ["looking at"], "device": "cpu"}
    assert result[0] == "model", "加载结果来自 from_checkpoint 而非 from_pretrained"
    _assert_home_untouched(tmp_path)


def test_download_flow_never_touches_injected_home(fake_relsgg, fake_hub,
                                                   tmp_path):
    """场景 1 全程注入 HOME：零新建（缓存必须落 models/hf-cache）。"""
    p3_l2_relsgg.load_model(repo_id=L2_REPO, allow_download=True)
    assert fake_hub.download_calls(), "下载必须发生"
    _assert_home_untouched(tmp_path)
    assert (tmp_path / "models" / "hf-cache").is_dir(), "缓存落点在工作目录"


# -- 场景 2：显式覆盖变量不注入 ----------------------------------
@pytest.mark.parametrize("var", ["HF_HOME", "HUGGINGFACE_HUB_CACHE",
                                 "HF_HUB_CACHE", "XDG_CACHE_HOME"])
def test_download_respects_explicit_cache_override(fake_relsgg, fake_hub,
                                                   monkeypatch, tmp_path, var):
    """显式设置任一覆盖变量：不注入 cache_dir，落点由调用方变量决定。"""
    monkeypatch.setenv(var, str(tmp_path / "explicit"))
    p3_l2_relsgg.load_model(repo_id=L2_REPO, allow_download=True)
    downloads = fake_hub.download_calls()
    assert len(downloads) == 1, fake_hub.calls
    assert downloads[0]["cache_dir"] is None, "覆盖变量已设置时不得注入"
    assert "local_files_only" not in downloads[0]
    assert "ignore_patterns" not in downloads[0]
    assert fake_relsgg.pretrained_calls == []
    assert fake_relsgg.checkpoint_calls, "下载后仍走 from_checkpoint 尾部"


def test_existing_local_snapshot_skips_download(fake_relsgg, fake_hub,
                                                monkeypatch, tmp_path):
    """本地已有快照：不调用 snapshot_download，直接用现有快照离线加载。"""
    local = tmp_path / "pre-seeded" / "snap"
    local.mkdir(parents=True)
    (local / "model.pth").write_bytes(b"c" * 1_200_000)
    monkeypatch.setattr(p3_l2_relsgg, "_local_snapshot_path",
                        lambda repo_id: str(local))
    result = p3_l2_relsgg.load_model(
        repo_id=L2_REPO, predicates=["next to"], allow_download=True)
    assert fake_hub.calls == [], "已有快照时不得再调 snapshot_download"
    assert fake_relsgg.pretrained_calls == []
    ckpt, kwargs = fake_relsgg.checkpoint_calls[0]
    assert Path(ckpt).resolve() == (local / "model.pth").resolve(), ckpt
    assert kwargs == {"predicates": ["next to"], "device": "cpu"}
    assert result[0] == "model"


# -- 场景 4：下载抛错 ------------------------------------------------------
def test_download_failure_raises_l2_unavailable(fake_relsgg, fake_hub):
    """下载抛错：包成 L2Unavailable（download 语义），绝不回退 from_pretrained。"""
    fake_hub.fail = OSError("网络不可达")
    with pytest.raises(p3_l2_relsgg.L2Unavailable) as info:
        p3_l2_relsgg.load_model(repo_id=L2_REPO, allow_download=True)
    message = str(info.value)
    assert "load_failed:download:" in message, message
    assert "OSError" in message, message
    assert "网络不可达" in message, message
    assert fake_relsgg.pretrained_calls == [], "下载失败不得回退 from_pretrained"
    assert fake_relsgg.checkpoint_calls == []


# -- 场景 5：缺 huggingface_hub -------------------------------------------
def test_missing_hub_raises_l2_unavailable_not_import_error(fake_relsgg,
                                                            monkeypatch):
    """无 huggingface_hub 且无本地快照：抛 L2Unavailable，不外漏 ImportError。"""
    monkeypatch.delitem(sys.modules, "huggingface_hub", raising=False)
    with pytest.raises(p3_l2_relsgg.L2Unavailable) as info:
        p3_l2_relsgg.load_model(repo_id=L2_REPO, allow_download=True)
    message = str(info.value)
    assert "no_snapshot" in message, message
    assert "huggingface_hub" in message, message
    assert fake_relsgg.pretrained_calls == [], "缺依赖也不得回退 from_pretrained"
    assert fake_relsgg.checkpoint_calls == []
