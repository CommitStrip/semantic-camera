"""默认 L2 的两处收尾缺陷：失败回归（先红后绿）。

缺陷 1：启动门禁在未写 l2 段时 section is None，
        但 l2 因默认装配被置 enabled=True，随后 section.get() 抛
        AttributeError -> 日志 'NoneType' object has no attribute 'get'。

缺陷 2：显式写未知 backend（如 backend="onnx"）且无旧式路径时，
        静默回落 RelSGG，等于替用户换了后端。
"""
import os
import sys

import pytest

REPO = r'D:\Program\Zcode\视觉未来\语义摄像头'
if REPO not in sys.path:
    sys.path.insert(0, REPO)


def _venue(**extra):
    v = {'version': '0.4', 'policy_defaults': 'generic',
         'cameras': [{'id': 'c1', 'enabled': True, 'source': 'x.mp4',
                      'source_kind': 'file',
                      'detector': {'engine': 'none'}}]}
    v.update(extra)
    return v


# ---- 缺陷 1：启动门禁不得因空 l2 段崩 ----------------

def test_startup_gate_handles_missing_l2_section():
    """未写 l2 段时，门禁取值不得抛 AttributeError。"""
    from scam import win11_convergence as wc
    problems = wc._gate_problems_for_venue(_venue())
    assert isinstance(problems, list), '必须返回问题列表，不得抛异常'


def test_startup_gate_marks_l2_gated_when_no_evidence():
    """显式开启 L2 但无证据：仍要记一条“未通过裁决”。"""
    from scam import win11_convergence as wc
    problems = wc._gate_problems_for_venue(_venue(l2={'enabled': True}))
    assert problems, '无证据时必须仍有发布限制记录'
    assert any('l2' in p for p in problems), '应包含 l2 的限制原因'


def test_startup_gate_silent_when_l2_defaults_off():
    """默认关闭的 L2 不产生发布限制记录（没开启就没有可裁决的对象）。"""
    from scam import win11_convergence as wc
    problems = wc._gate_problems_for_venue(_venue())
    assert not any('l2' in p for p in problems), (
        'L2 默认关闭时不该凭空产生 l2 门禁记录：%r' % (problems,))


def test_startup_gate_no_attributeerror_text():
    """门禁产生的原因里不得出现 NoneType.get 这类崩溃痕迹。"""
    from scam import win11_convergence as wc
    joined = ' '.join(wc._gate_problems_for_venue(_venue()))
    assert 'NoneType' not in joined
    assert 'has no attribute' not in joined


def test_startup_gate_respects_explicit_disable():
    """显式关闭 L2：不装配，也就不该有 l2 的发布限制记录。"""
    from scam import win11_convergence as wc
    problems = wc._gate_problems_for_venue(
        _venue(l2={'enabled': False}))
    assert not any('l2' in p for p in problems)


def test_startup_gate_blocks_when_evidence_missing_for_l4():
    """l4 显式开启但无证据：必须记录发布受限（门禁未被放宽）。"""
    from scam import win11_convergence as wc
    problems = wc._gate_problems_for_venue(
        _venue(l4={'enabled': True}))
    assert any('l4' in p for p in problems)


# ---- 缺陷 2：未知 backend 不得静默替换 ----------------

def test_unknown_backend_is_rejected():
    """显式未知 backend：必须报配置错误，不得回落 RelSGG。"""
    from scam import win11_convergence as wc
    with pytest.raises(wc.L2ConfigError) as info:
        wc._build_l2_runner(_venue(l2={'enabled': True,
                                       'backend': 'onnx'}))
    assert 'onnx' in str(info.value)


def test_unknown_backend_error_message_lists_supported():
    from scam import win11_convergence as wc
    with pytest.raises(wc.L2ConfigError) as info:
        wc._build_l2_runner(_venue(l2={'enabled': True,
                                       'backend': 'yolo'}))
    text = str(info.value)
    assert 'relsgg' in text, '错误信息应列出受支持取值'


def test_unknown_backend_with_legacy_paths_still_legacy():
    """写了旧式成对路径：仍走旧式后端，不因 backend 未知而报错。"""
    import tempfile
    from scam import win11_convergence as wc
    with tempfile.TemporaryDirectory() as tmp:
        repo = os.path.join(tmp, 'repo')
        ckpt = os.path.join(tmp, 'ckpt.pth')
        os.makedirs(repo, exist_ok=True)
        open(ckpt, 'wb').write(b'x')
        runner = wc._build_l2_runner(_venue(l2={
            'enabled': True, 'backend': 'weird',
            'repo_path': repo, 'checkpoint': ckpt}))
        assert getattr(runner, 'backend_kind', None) == 'legacy'


def test_explicit_enable_still_assembles_relsgg():
    """显式开启仍装配 relsgg（默认关闭未被误扩成"关死"）。"""
    from scam import win11_convergence as wc
    runner = wc._build_l2_runner(_venue(l2={'enabled': True}))
    assert getattr(runner, 'backend_kind', None) == 'unlimited-svg'


def test_default_config_does_not_assemble():
    """新配置缺 l2 段：默认关闭（P81 减法 B）。"""
    from scam import win11_convergence as wc
    assert wc._build_l2_runner(_venue()) is None


def test_empty_l2_section_does_not_assemble():
    from scam import win11_convergence as wc
    assert wc._build_l2_runner(_venue(l2={})) is None


def test_explicit_relsgg_still_works():
    from scam import win11_convergence as wc
    runner = wc._build_l2_runner(_venue(l2={'enabled': True,
                                            'backend': 'relsgg'}))
    # 显式指定 relsgg 时仍走 relsgg：默认值改了，显式选择不能被覆盖。
    assert getattr(runner, 'backend_kind', None) == 'relsgg'


def test_legacy_config_not_enabled():
    """旧配置（无 policy_defaults 标记）：保持不装配。"""
    from scam import win11_convergence as wc
    legacy = _venue()
    legacy.pop('policy_defaults')
    assert wc._build_l2_runner(legacy) is None


def test_legacy_paths_missing_files_returns_none():
    """旧式路径成对但文件不存在：返回 None（模型不可用）。"""
    from scam import win11_convergence as wc
    assert wc._build_l2_runner(_venue(l2={
        'enabled': True, 'repo_path': '/nope/repo',
        'checkpoint': '/nope/ckpt.pth'})) is None


def test_legacy_paths_unpaired_returns_none():
    """旧式路径只给一个：返回 None 并说明需成对。"""
    from scam import win11_convergence as wc
    assert wc._build_l2_runner(_venue(l2={
        'enabled': True, 'repo_path': '/nope/repo'})) is None
