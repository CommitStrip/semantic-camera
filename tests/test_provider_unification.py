"""装配统一：本地 VLM 只能有一个构造入口，两处各拼一遍必然漏改。"""

from __future__ import annotations

import pytest


def test_build_provider_uses_shared_builder(monkeypatch):
    from scam import models

    calls = {}

    def fake_builder(model_path, **kwargs):
        calls["path"] = model_path
        calls["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(models, "build_local_transformers", fake_builder)
    provider = models.build_provider({
        "channel": "transformers",
        "model_path": "/models/vlm",
        "timeout": 90,
        "max_new_tokens": 321,
    })
    assert provider is not None
    assert calls["path"] == "/models/vlm"
    assert calls["kwargs"]["timeout"] == 90
    assert calls["kwargs"]["max_new_tokens"] == 321


def test_l3_backend_uses_shared_builder(monkeypatch):
    from scam import models
    from scam.win11_l3_backend import LocalTransformersL3Backend

    calls = {}

    def fake_builder(model_path, **kwargs):
        calls["path"] = model_path
        calls["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(models, "build_local_transformers", fake_builder)
    # 只验证装配委托关系：不真正加载模型
    built = LocalTransformersL3Backend._build_provider(
        "/models/vlm", 90, None, max_new_tokens=321)
    assert built is not None
    assert calls["path"] == "/models/vlm"
    assert calls["kwargs"]["max_new_tokens"] == 321


def test_no_duplicate_local_transformers_construction():
    """除了 models.build_local_transformers，不应再有别处**真正构造**它。

    用 AST 而不是文本匹配：文档字符串里提到类名不算构造点。
    """
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "scam"
    offenders = []
    for path in root.rglob("*.py"):
        if path.name == "models.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name == "LocalTransformers":
                offenders.append("%s:%d" % (path.name, node.lineno))
    assert offenders == [], "仍有绕过统一入口的构造点：%s" % offenders
