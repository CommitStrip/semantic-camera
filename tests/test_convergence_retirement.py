"""旧理解链退役守卫：收敛入口不得重新链接旧链模块。"""

from __future__ import annotations


def test_convergence_module_does_not_import_semantic_updater():
    import inspect

    import scam.nvr_runtime as conv

    source = inspect.getsource(conv)
    # 说明文字可以提到旧链；真正要禁止的是导入/构造旧链。
    assert "from .semantic_updater" not in source
    assert "import semantic_updater" not in source
    assert "SemanticUpdater(" not in source
