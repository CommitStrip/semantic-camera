"""models_root() 默认落点合同：Linux 相对 models/。

Linux 部署合同（deploy/install.sh 模板）写的是相对 ``models/rtmdet-n-person.onnx``，
模型根默认必须落在同一布局：工作目录下相对 ``models/``（systemd WorkingDirectory
决定绝对落点）。不得默认写、也不得创建 ``$HOME/.local/share/semantic-camera/models``。
用户数据目录类环境变量（历史落点）不得影响默认链。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scam import model_registry


@pytest.fixture(autouse=True)
def _clean_path_env(monkeypatch):
    """三个相关环境变量一律先清空，默认链判定不依赖本机环境。"""
    for name in ("SEMANTIC_CAMERA_MODELS", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.delenv(name, raising=False)


# -- Linux 默认落点 ----------------------------------------------------
def test_linux_default_is_relative_models_under_working_dir(
        monkeypatch, tmp_path):
    """未设置任何环境变量：Linux 默认 = 工作目录下的相对 models/。"""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    root = model_registry.models_root()
    assert root == Path("models")
    assert root.resolve() == tmp_path / "models", "绝对落点由 WorkingDirectory 决定"


def test_linux_default_never_touches_home_share(monkeypatch, tmp_path):
    """默认解析不得写、也不得创建 $HOME/.local/share/semantic-camera/models。"""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    assert model_registry.models_root() == Path("models")
    assert not (home / ".local" / "share" / "semantic-camera").exists()
    assert not (tmp_path / "models").exists(), "解析本身不创建目录"


def test_linux_default_ignores_user_data_dirs(monkeypatch, tmp_path):
    """Linux 默认链不再使用 LOCALAPPDATA / XDG_DATA_HOME 这类用户数据落点。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.chdir(tmp_path)
    assert model_registry.models_root() == Path("models")


def test_linux_works_without_platform_patch(monkeypatch, tmp_path):
    """不模拟平台时（本箱即 Linux），默认也必须是相对 models/。"""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    assert model_registry.models_root() == Path("models")


def test_linux_default_without_env_on_native_posix(monkeypatch, tmp_path):
    """原生 POSIX、无平台模拟：Linux 默认 = 相对 models/，不落用户数据目录。"""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    root = model_registry.models_root()
    assert root == Path("models")
    assert root != Path.home() / ".local" / "share" / "semantic-camera" / "models"


# -- SEMANTIC_CAMERA_MODELS 仍然最优先 ----------------------------------
def test_semantic_camera_models_still_wins_on_linux(monkeypatch, tmp_path):
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path / "custom"))
    assert model_registry.models_root() == tmp_path / "custom"
