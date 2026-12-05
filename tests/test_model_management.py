"""模型管理：清单、下载前置校验、体检判定。全部离线可测。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scam import model_doctor, model_fetch, model_registry

#: 默认检测模型（RTMDet-n，Apache-2.0）。它不进版本库：.gitignore 忽略 *.onnx，
#: 全新 clone 里没有这个文件。缺失时相关断言跳过，而不是假装通过或报失败。
DEFAULT_DETECTOR = "rtmdet-n-person"
_SKIP_NO_DETECTOR = (
    "检测模型不随仓库分发（*.onnx 不入库），"
    "用 scripts/model.py pull rtmdet-n-person 获取后再跑")


def _require_detector():
    """默认检测模型文件缺失时跳过（资源不在本机，不是代码缺陷）。"""
    if not model_registry.is_installed(DEFAULT_DETECTOR):
        pytest.skip(_SKIP_NO_DETECTOR)
    return model_registry.model_file(DEFAULT_DETECTOR)


# -- 注册表 -----------------------------------------------------------
def test_catalog_entries_have_required_fields():
    for name, item in model_registry.catalog().items():
        assert item.get("kind") in model_registry.KINDS, name
        assert item.get("title"), name
        assert item.get("hf_repo") or item.get("bundled"), name


def test_entry_unknown_raises_with_options():
    with pytest.raises(KeyError) as captured:
        model_registry.entry("no-such-model")
    message = str(captured.value)
    assert "internvl-1b" in message, "错误信息要列出可选模型"


def test_models_root_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path / "custom"))
    assert model_registry.models_root() == tmp_path / "custom"


def test_detector_is_a_single_file_model(monkeypatch, tmp_path):
    """检测器是单文件模型：落位路径是 <根>/<名字>/<文件名>，不是目录。"""
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path))
    target = model_registry.model_file(DEFAULT_DETECTOR)
    assert target is not None
    assert target == tmp_path / DEFAULT_DETECTOR / "rtmdet-n-person.onnx"
    # 单文件模型未下载时不算已安装
    assert model_registry.is_installed(DEFAULT_DETECTOR) is False
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    assert model_registry.is_installed(DEFAULT_DETECTOR) is True


def test_downloaded_model_path_is_root_name(monkeypatch, tmp_path):
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path))
    assert model_registry.install_dir("internvl-1b") == tmp_path / "internvl-1b"
    assert model_registry.is_installed("internvl-1b") is False


def test_is_installed_requires_non_empty_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path))
    (tmp_path / "internvl-1b").mkdir()
    assert model_registry.is_installed("internvl-1b") is False, "空目录不算已安装"
    (tmp_path / "internvl-1b" / "config.json").write_text("{}", encoding="utf-8")
    assert model_registry.is_installed("internvl-1b") is True


def test_write_and_read_installed(monkeypatch, tmp_path):
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path))
    model_registry.write_installed("internvl-1b", {"repo": "x", "size_mb": 1.5})
    payload = model_registry.read_installed("internvl-1b")
    assert payload["repo"] == "x"


def test_read_installed_missing_returns_none(monkeypatch, tmp_path):
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path))
    assert model_registry.read_installed("internvl-1b") is None


def test_missing_requirements_reports_names():
    # 检测器需要 onnxruntime，本机已装；这里只验证接口形状
    assert isinstance(model_registry.missing_requirements(DEFAULT_DETECTOR),
                      list)


# -- 下载前置校验 -----------------------------------------------------
def test_pull_already_installed_is_skipped():
    """已安装时 pull 只回报 already，不重复下载。"""
    _require_detector()
    result = model_fetch.pull(DEFAULT_DETECTOR)
    assert result["skipped"] == "already"
    assert Path(result["path"]).is_file()


def test_pull_dry_run_does_not_download(monkeypatch, tmp_path):
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path))
    result = model_fetch.pull("internvl-1b", dry_run=True)
    assert result["dry_run"] is True
    assert not (tmp_path / "internvl-1b").exists(), "dry-run 不得创建目录"


def test_pull_already_installed_skips(monkeypatch, tmp_path):
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path))
    target = tmp_path / "internvl-1b"
    target.mkdir()
    (target / "config.json").write_text("{}", encoding="utf-8")
    result = model_fetch.pull("internvl-1b")
    assert result["skipped"] == "already"


def test_pull_missing_dependency_is_actionable(monkeypatch, tmp_path):
    """缺依赖时要在下载前就说清楚，不能下完 2GB 才报错。"""
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path))
    monkeypatch.setitem(model_registry.CATALOG, "fake-vlm", {
        "kind": "vlm", "title": "假模型", "hf_repo": "x/y",
        "requires": ("definitely_missing_module_xyz",)})
    with pytest.raises(model_fetch.FetchError) as captured:
        model_fetch.pull("fake-vlm")
    assert "definitely_missing_module_xyz" in str(captured.value)
    assert not (tmp_path / "fake-vlm").exists()


def test_pull_offline_mode_refuses(monkeypatch, tmp_path):
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    with pytest.raises(model_fetch.FetchError) as captured:
        model_fetch.pull("internvl-1b")
    assert "离线" in str(captured.value)


# -- 体检 -------------------------------------------------------------
def test_verify_local_rejects_missing_dir(tmp_path):
    with pytest.raises(model_doctor.DoctorError) as captured:
        model_doctor.verify_local_model(str(tmp_path / "nope"))
    assert "不存在" in str(captured.value)


def test_verify_local_rejects_empty_path():
    with pytest.raises(model_doctor.DoctorError):
        model_doctor.verify_local_model("")


def test_verify_cloud_requires_endpoint_and_key():
    with pytest.raises(model_doctor.DoctorError) as captured:
        model_doctor.verify_cloud_endpoint("", "m")
    assert "前缀" in str(captured.value)
    with pytest.raises(model_doctor.DoctorError) as captured:
        model_doctor.verify_cloud_endpoint("https://x/v1", "m")
    assert "密钥" in str(captured.value)


def test_diagnose_disabled_explains_effect():
    """未启用要说清后果，而不是只说“未启用”。"""
    _report, problems = model_doctor.diagnose({"enabled": False})
    assert any("不会生成描述" in item for item in problems)


def test_diagnose_cloud_lists_each_missing_field():
    _report, problems = model_doctor.diagnose(
        {"enabled": True, "provider": "cloud"})
    joined = " ".join(problems)
    assert "云 API 前缀" in joined
    assert "云模型名" in joined
    assert "云密钥" in joined


def test_diagnose_missing_path_reports_it(tmp_path):
    _report, problems = model_doctor.diagnose(
        {"enabled": True, "provider": "local",
         "model_path": str(tmp_path / "gone")})
    assert any("不存在" in item for item in problems)


def test_diagnose_ok_has_no_problems(tmp_path):
    model_dir = tmp_path / "m"
    model_dir.mkdir()
    _report, problems = model_doctor.diagnose(
        {"enabled": True, "provider": "local", "model_path": str(model_dir)})
    assert problems == []


def test_verify_registered_rejects_non_vlm():
    with pytest.raises(model_doctor.DoctorError) as captured:
        model_doctor.verify_registered(DEFAULT_DETECTOR)
    assert "不是理解模型" in str(captured.value)


# -- 假通过回归：None 回复不得算成功 -----------------------------------
def test_reply_text_rejects_none():
    """曾经 str(None) 得到字符串 "None" 从而假通过，这是真实踩过的坑。"""
    with pytest.raises(model_doctor.DoctorError) as captured:
        model_doctor._reply_text(None)
    assert "None" in str(captured.value)


def test_reply_text_rejects_empty_string():
    with pytest.raises(model_doctor.DoctorError):
        model_doctor._reply_text("   ")


def test_reply_text_reads_dict_text_field():
    assert model_doctor._reply_text({"text": "两个"}) == "两个"


def test_reply_text_rejects_dict_without_text():
    with pytest.raises(model_doctor.DoctorError) as captured:
        model_doctor._reply_text({"other": 1})
    assert "没有可用文本" in str(captured.value)


def test_reply_text_rejects_unexpected_type():
    with pytest.raises(model_doctor.DoctorError) as captured:
        model_doctor._reply_text(123)
    assert "无法识别" in str(captured.value)


def test_unknown_model_is_its_own_type():
    """未知模型不能与普通字典缺键混为一谈（否则会误报成“未知模型”）。"""
    with pytest.raises(model_registry.UnknownModel):
        model_registry.entry("nope")


def test_fetch_rejects_unknown_model():
    with pytest.raises(model_registry.UnknownModel):
        model_fetch.pull("nope")
