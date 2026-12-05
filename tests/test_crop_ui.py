"""旧裁图面板已退场，等价约束落在事件详情模块与后端裁图契约。

旧 ``workbench.html`` 的 ``crop_evidence``/``关系拆图``/``打开裁剪图`` 面板
与证据 id 直拼断言随页面删除；裁图的列表、增强标记与判断理由由后端
``convergence_event_detail`` 保证（见 ``test_crop_meta_ui.py`` 与
``test_crop_evidence_api.py``）。新详情页只消费后端给的 ``content_url``，
不在前端拼证据地址。
"""

from __future__ import annotations

from tests.ui_assets import read_ui_js


def test_event_detail_media_urls_come_from_backend():
    """详情模块的关键画面/缩略图地址都来自后端 content_url。"""
    detail = read_ui_js("components/event-detail.js")
    assert "const frames = detail.keyframes || [];" in detail
    assert "first.content_url" in detail
    assert "frame.content_url" in detail
    # 旧裁图面板退场：详情里不再有 crop 区块，也不在前端拼证据直链。
    assert "crop_evidence" not in detail
    assert "/api/convergence/evidence/" not in detail
