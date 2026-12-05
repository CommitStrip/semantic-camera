"""自检基础集必须与本包实际携带的依赖一致。"""

from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _hook_source():
    return (REPO / "packaging" / "runtime_hook_deps.py").read_text(
        encoding="utf-8")


def test_base_required_matches_packaged_scope():
    """基础集不得包含构建时排除的重依赖。"""
    source = _hook_source()
    start = source.index("BASE_REQUIRED = (")
    end = source.index(")", start) + 1
    block = source[start:end]
    for excluded in ("torch", "transformers", "tokenizers", "safetensors"):
        assert '"%s"' % excluded not in block, excluded
    for packaged in ("numpy", "cv2", "onnxruntime"):
        assert '"%s"' % packaged in block, packaged


def test_hook_exits_with_status_code():
    source = _hook_source()
    assert "sys.exit(0 if all_ok else 1)" in source
    assert "all_ok" in source


def test_hook_reports_json_and_flushes():
    source = _hook_source()
    assert "json.dumps(report" in source
    assert "sys.stdout.flush()" in source
