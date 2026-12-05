"""通用 HF VLM 通道（channel="hf-vlm"）：不绑定任何模型族。

背景：本地 L3 曾把 InternVL 的加载契约、448 固定输入、<IMG_CONTEXT> 多图协议
写死在 LocalTransformers 里，换模型就得改产品代码。scam/hf_vlm.py 用 Hugging
Face 标准接口（AutoProcessor + generate）实现同一语义，与 InternVL 通道**并列
而非替换**。

本测试锁住"最小化改造、最大化兼容"的两条硬约束：
1. 既有 transformers 通道行为不变（InternVL 仍走原路径）；
2. 新通道不出现任何模型专属常量——它是模型无关的。
"""

from __future__ import annotations

import inspect
import pathlib

import pytest

from scam import models

REPO = pathlib.Path(__file__).resolve().parents[1]
HF_VLM = REPO / "scam" / "hf_vlm.py"


def test_hf_vlm_is_a_separate_channel_not_a_replacement():
    """新增通道与既有 transformers 通道并存。"""
    provider = models.build_provider({"channel": "hf-vlm",
                                      "model_path": "Qwen/Qwen3.5-2B"})
    assert provider is not None
    assert provider.name == "hf-vlm"
    assert provider.model_id == "Qwen3.5-2B"


def test_existing_transformers_channel_is_untouched():
    """既有通道仍返回 LocalTransformers（InternVL 行为逐字节不变）。"""
    provider = models.build_provider({"channel": "transformers",
                                      "model_path": "OpenGVLab/InternVL3_5-1B-Instruct"})
    assert provider is not None
    assert type(provider).__name__ == "LocalTransformers"


def test_hf_vlm_contract_matches_l3_adapter_expectations():
    """L3 适配层依赖的那几个成员必须存在。"""
    provider = models.build_provider({"channel": "hf-vlm",
                                      "model_path": "Qwen/Qwen3.5-2B"})
    for name in ("_ensure_loaded", "understand_frames", "understand",
                 "understand_text", "last_usage", "model_id"):
        assert hasattr(provider, name), f"缺少 L3 依赖的成员 {name}"
    # _model 为 None 表示尚未装配（loaded 状态据此判定）
    assert provider._model is None


def test_local_usage_is_unknown_not_zero():
    """本地推理没有服务端回传：用量必须是 None（未知），绝不是 0。"""
    provider = models.build_provider({"channel": "hf-vlm",
                                      "model_path": "Qwen/Qwen3.5-2B"})
    usage = provider.last_usage()
    assert usage["input_tokens"] is None
    assert usage["output_tokens"] is None
    assert usage["source"] == "unavailable"


def test_hf_vlm_module_has_no_model_specific_constants():
    """新通道不得复制 InternVL 的模型专属协议（否则又是"换模型改代码"）。

    用 AST 剥掉所有字符串常量后再检查：文档字符串里解释"为什么不再用
    <IMG_CONTEXT>"是正当的，代码里真的出现该协议才是问题。
    """
    import ast
    tree = ast.parse(HF_VLM.read_text(encoding="utf-8"))
    # docstring 也是 Constant 节点：先收集再排除，只看真正参与运行的字符串
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                            ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                docstrings.add(id(body[0].value))
    literals = [node.value for node in ast.walk(tree)
                if isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstrings]
    joined = "\n".join(literals)
    for forbidden in ("IMG_CONTEXT", "num_patches_list", "extract_feature",
                      "force_image_size", "Resize((448"):
        assert forbidden not in joined, \
            f"hf_vlm.py 的代码里出现了模型专属协议 {forbidden}"


def test_loading_is_offline_only():
    """加载只走本地快照，不触网。"""
    source = inspect.getsource(
        __import__("scam.hf_vlm", fromlist=["HFVisionProvider"]).HFVisionProvider._ensure_loaded)
    assert "local_files_only=True" in source
    assert "trust_remote_code=True" in source


def test_missing_frames_are_annotated_not_faked():
    """缺帧只在提示里标注，不伪造图像。"""
    source = HF_VLM.read_text(encoding="utf-8")
    assert "第%d帧缺失" in source or "帧缺失" in source
    assert "全部帧缺失" in source
