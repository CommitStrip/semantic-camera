"""L2 执行器装配：默认关闭，显式开启必须真正创建执行器。

历史（第 20/23 轮）：新配置无 l2 段曾被当作"尝试装配"，验收要求是
"默认配置必须真正创建执行器"。P81 减法 B 翻转了这条默认值——
出厂配置显式写 l2.enabled=false，缺键也不装配——但**装配能力本身
没有被弱化**：显式 enabled=true 仍然必须创建可调用执行器，
且不能因为默认关闭就把 backend 校验、路径校验一起放宽。

因此本文件现在的断言分两半：
1. 默认/缺键/空段 -> 不装配（默认值，不是能力缺失）；
2. 显式 enabled=true -> 真正创建执行器（能力仍在，覆盖 relsgg 与
   legacy 两条后端、缺模型时加载期报 unavailable、禁止联网下载）。
"""

from __future__ import annotations

import pytest


def _venue(**extra):
    v = {'version': '0.4', 'policy_defaults': 'generic',
         'cameras': [{'id': 'c1', 'enabled': True,
                      'source_kind': 'file', 'source': 'x.mp4',
                      'detector': {'engine': 'none'}}]}
    v.update(extra)
    return v


def test_default_config_does_not_assemble_runner():
    """新配置没写 l2 段：不装配（出厂默认关闭）。"""
    from scam.win11_convergence import _build_l2_runner
    assert _build_l2_runner(_venue()) is None, (
        '新配置缺 l2 段时不得默认装配 L2 执行器')


def test_explicit_enable_creates_real_runner():
    """显式 enabled=true 必须真正创建可调用执行器（能力未被默认值削弱）。"""
    from scam.win11_convergence import _build_l2_runner
    runner = _build_l2_runner(_venue(l2={'enabled': True}))
    assert runner is not None, '显式开启必须装配 L2 执行器'
    assert callable(runner), '必须是可调用执行器'
    assert getattr(runner, 'backend_kind', None) == 'unlimited-svg', (
        '未指定后端时走默认 unlimited-svg（L2 默认已从 relsgg 切换）')


def test_empty_l2_section_does_not_assemble():
    """空 l2 段等价于"没配"：不装配，而不是当成开启。"""
    from scam.win11_convergence import _build_l2_runner
    assert _build_l2_runner(_venue(l2={})) is None


def test_explicit_disable_still_returns_none():
    from scam.win11_convergence import _build_l2_runner
    assert _build_l2_runner(_venue(l2={'enabled': False})) is None


def test_explicit_backend_preserved():
    from scam.win11_convergence import _build_l2_runner
    runner = _build_l2_runner(_venue(l2={'enabled': True,
                                       'backend': 'relsgg'}))
    assert runner is not None
    assert getattr(runner, 'backend_kind', None) == 'relsgg'


def test_legacy_repo_path_config_not_hijacked():
    from scam.win11_convergence import _build_l2_runner
    runner = _build_l2_runner(_venue(l2={
        'enabled': True,
        'repo_path': '/nonexistent/repo',
        'checkpoint': '/nonexistent/ckpt.pth'}))
    assert runner is None, '旧式路径缺失应返回 None，不得转向 relsgg'


def test_missing_model_runner_raises_unavailable():
    from scam.win11_convergence import _build_l2_runner
    runner = _build_l2_runner(_venue(l2={
        'enabled': True,
        'repo_id': 'nonexistent/fake-xyz',
        'allow_download': False}))
    assert runner is not None, '装配应成功（加载时才失败）'
    import numpy as np
    ctx = {'frames': [np.zeros((64, 64, 3), dtype=np.uint8)],
           'l1_boxes_px': [[1, 1, 30, 30], [30, 30, 60, 60]],
           'l1_labels': ['person', 'person'],
           'event': {'camera_id': 'c', 'run_id': 'r'}}
    from scam.p3_l2 import L2Unavailable
    with pytest.raises(L2Unavailable):
        runner(ctx)


def test_offline_path_never_calls_network_downloader(monkeypatch):
    """禁止下载时不得走 from_pretrained（它内部会 snapshot_download 联网）。"""
    from scam import p3_l2_relsgg as mod

    called = {'pretrained': 0, 'checkpoint': 0}

    class _Fake:
        @classmethod
        def from_pretrained(cls, repo_id, **kwargs):
            called['pretrained'] += 1
            return 'PRETRAINED'

        @classmethod
        def from_checkpoint(cls, ckpt, **kwargs):
            called['checkpoint'] += 1
            return 'CHECKPOINT'

    monkeypatch.setattr(mod, '_load_relsgg',
                        lambda repo_path=None: _Fake)
    monkeypatch.setattr(mod, '_local_snapshot_path',
                        lambda repo_id: '/fake/snapshot')
    monkeypatch.setattr(mod.os.path, 'isfile', lambda p: True)

    result = mod.load_model(repo_id='x/y', allow_download=False)
    assert result == 'CHECKPOINT'
    assert called['pretrained'] == 0, '禁止下载时绝不能调 from_pretrained'
    assert called['checkpoint'] == 1


def test_offline_missing_snapshot_raises_not_cached(monkeypatch):
    """本地无快照且禁止下载：明确报 not_cached，不联网。"""
    from scam import p3_l2_relsgg as mod

    class _Fake:
        @classmethod
        def from_pretrained(cls, *a, **kw):
            raise AssertionError('must not be called')

    monkeypatch.setattr(mod, '_load_relsgg',
                        lambda repo_path=None: _Fake)
    monkeypatch.setattr(mod, '_local_snapshot_path',
                        lambda repo_id: None)
    import pytest as _pytest
    with _pytest.raises(mod.L2Unavailable) as info:
        mod.load_model(repo_id='x/y', allow_download=False)
    assert 'not_cached' in str(info.value)

