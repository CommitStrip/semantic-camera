"""默认配置下 L2 执行器装配：失败回归（先红后绿）。

问题（本轮复核确认）：
1. 新配置无 l2 段 -> decision=try，但 _build_l2_runner 因无 backend/
   无 repo_path/checkpoint 直接返回 None -> 被记成 disabled/no_l2_runner。
2. _l2_local_snapshot_exists 已定义但未接入装配路径。
3. load_model 在 TypeError 后 pop(local_files_only) 再试 -> 可能联网。

验收要求：默认配置必须真正创建执行器，不能只断言 decision。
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


def test_default_config_creates_real_runner():
    from scam.nvr_runtime import _build_l2_runner
    runner = _build_l2_runner(_venue())
    assert runner is not None, '默认配置必须装配 L2 执行器'
    assert callable(runner), '必须是可调用执行器'


def test_default_runner_uses_relsgg_backend():
    from scam.nvr_runtime import _build_l2_runner
    runner = _build_l2_runner(_venue())
    assert runner is not None
    assert getattr(runner, 'backend_kind', None) == 'relsgg'


def test_empty_l2_section_also_assembles():
    from scam.nvr_runtime import _build_l2_runner
    runner = _build_l2_runner(_venue(l2={}))
    assert runner is not None


def test_explicit_disable_still_returns_none():
    from scam.nvr_runtime import _build_l2_runner
    assert _build_l2_runner(_venue(l2={'enabled': False})) is None


def test_explicit_backend_preserved():
    from scam.nvr_runtime import _build_l2_runner
    runner = _build_l2_runner(_venue(l2={'enabled': True,
                                       'backend': 'relsgg'}))
    assert runner is not None
    assert getattr(runner, 'backend_kind', None) == 'relsgg'


def test_legacy_repo_path_config_not_hijacked():
    from scam.nvr_runtime import _build_l2_runner
    runner = _build_l2_runner(_venue(l2={
        'enabled': True,
        'repo_path': '/nonexistent/repo',
        'checkpoint': '/nonexistent/ckpt.pth'}))
    assert runner is None, '旧式路径缺失应返回 None，不得转向 relsgg'


def test_missing_model_runner_raises_unavailable():
    from scam.nvr_runtime import _build_l2_runner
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

