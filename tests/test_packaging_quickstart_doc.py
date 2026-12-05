# -*- coding: utf-8 -*-
"""发行包上手说明合同：包内用户文档必须与当前产品能力一致，
不得承诺未实现的能力，不得包含内部代号或本机路径。

对应文档：packaging/win11-上手说明.md（build_win11.py 打包为 使用说明.md）。
"""
from pathlib import Path

_DOC = (Path(__file__).resolve().parents[1]
        / "packaging" / "win11-上手说明.md")


def _text():
    return _DOC.read_text(encoding="utf-8")


def test_feedback_is_described_as_record_only():
    """用户意见只如实描述为记录，不得宣称复用会降低成本。"""
    text = _text()
    assert "不会自动改变后续识别" in text, \
        "须明确说明用户意见目前不改变识别"
    for false_promise in ("转入本地模式复用", "减少重复理解成本"):
        assert false_promise not in text, \
            f"不得保留未实现的能力承诺：{false_promise}"


def test_exit_matches_launcher_contract():
    """退出方式按启动器实际行为书写：控制台 Ctrl+C 为推荐路径。"""
    assert "Ctrl+C" in _text()


def test_wizard_documents_optional_understanding():
    """首次设置须覆盖图片理解可选项与云端外发提示。"""
    text = _text()
    assert "启用图片理解" in text
    assert "外发" in text, "云端提供方必须提示画面外发"


def test_recording_and_model_caveats_honest():
    text = _text()
    assert "录像默认关闭" in text
    assert "可能不准确" in text, "模型描述须带不确定性提示"
    assert "未做代码签名" in text


def test_multi_class_support_documented():
    text = _text()
    assert "COCO" in text and "person" in text, \
        "须说明检测类别默认 person 且可按 COCO 名称扩展"


def test_no_unverified_claims():
    """不得出现未经验证的准确率或时延承诺。"""
    text = _text()
    assert "准确率" not in text
    assert "≤" not in text


def test_no_internal_names_or_machine_paths():
    """公开文档不得含内部代号、内部目录与本机绝对路径。"""
    lowered = _text().lower()
    for token in ("zcode", ".codex", "win11-context", "linux-context",
                  "work/c"):
        assert token not in lowered, f"不得出现内部内容：{token}"
    for machine in ("C:\\Users", "D:\\Program", "C:/Users"):
        assert machine not in _text(), f"不得出现本机路径：{machine}"
