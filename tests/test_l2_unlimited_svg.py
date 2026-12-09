"""Tests for ERNIE Unlimited-SVG L2 visual-structure backend and L2 -> L3 fusion."""
from __future__ import annotations

import json

import numpy as np
import pytest

from scam import ui_api
from scam.config import validate_venue
from scam.convergence_factory import build_runtime
from scam.db import connect, init_schema
from scam.event_store import EventStore
from scam.l2_unlimited_svg import (
    UnlimitedSvgClient,
    parse_svg_structure,
    render_svg_preview,
    summarize_svg_for_prompt,
)
from scam.local_engine_probe import probe_local_engines
from scam.local_openai_l3 import LocalOpenAIVisionBackend
from scam.p3_l2 import L2Unavailable
from scam.p3_pipeline import EnhancementPipeline
from scam.server import WorkbenchState
from scam.slow_path import L1Budget, L1Handoff
from scam.understanding_worker import UnderstandingWorker


_SAMPLE_SVG = """```svg
<svg viewBox="0 0 1000 1000" xmlns="http://www.w3.org/2000/svg">
  <rect x="0" y="0" width="1000" height="1000" fill="#111111" />
  <g transform="translate(50, 50)">
    <rect x="50" y="50" width="200" height="300" fill="#ef4444" />
  </g>
  <circle cx="820" cy="800" r="90" fill="#3b82f6" />
  <polygon points="400,400 600,400 500,600" fill="#22c55e" />
  <path d="M 100 700 L 200 750 L 150 850 Z" stroke="#eab308" fill="none" />
  <text x="120" y="140">快递箱</text>
</svg>
```"""


def test_parse_svg_structure_and_xxe_safety_and_render():
    with pytest.raises(ValueError, match="unsafe_svg_doctype_rejected"):
        parse_svg_structure(
            '<!DOCTYPE svg [<!ENTITY xxe "bad">]><svg viewBox="0 0 10 10"></svg>'
        )

    parsed = parse_svg_structure(_SAMPLE_SVG, max_elements=10)
    assert parsed["backend"] == "unlimited-svg"
    assert parsed["viewbox"] == [1000.0, 1000.0]
    # Full-canvas background rect is excluded when foreground shapes exist.
    assert parsed["element_count"] == 5
    assert parsed["regions"][0]["tag"] == "rect"
    assert parsed["regions"][0]["zone"] == "左上"
    assert parsed["regions"][0]["color"] == "#ef4444"
    assert parsed["texts"] == ["快递箱"]
    assert "#ef4444" in parsed["dominant_colors"]
    assert "#3b82f6" in parsed["dominant_colors"]

    summary = summarize_svg_for_prompt(parsed)
    assert "画面几何与颜色参考（Unlimited-SVG" in summary
    assert "快递箱" in summary

    img = render_svg_preview(_SAMPLE_SVG, width=320, height=180)
    assert img is not None
    assert img.shape == (180, 320, 3)
    assert img.dtype == np.uint8
    assert int(img.std()) > 0


def test_unlimited_svg_client_ssrf_guard_and_extraction():
    with pytest.raises(ValueError):
        UnlimitedSvgClient(base_url="https://api.openai.com/v1")

    captured: list[tuple[str, dict]] = []

    def _ok_req(url: str, *, body: dict, timeout_s: float = 30.0):
        captured.append((url, body))
        return 200, {"choices": [{"message": {"content": _SAMPLE_SVG}}]}

    client = UnlimitedSvgClient(
        base_url="http://127.0.0.1:8000",
        model="baidu/Unlimited-SVG",
        output_mode="both",
        requester=_ok_req,
    )
    assert client.base_url == "http://127.0.0.1:8000/v1"
    assert client.capabilities()["requires_boxes"] is False
    assert client.capabilities()["license"] == "MIT"

    frame = np.zeros((120, 160, 3), dtype=np.uint8)
    out = client.extract(frame)
    assert captured and captured[0][0] == "http://127.0.0.1:8000/v1/chat/completions"
    assert out["structure"]["regions"][0]["color"] == "#ef4444"
    assert out["rendered"] is not None

    bad_client = UnlimitedSvgClient(
        base_url="http://127.0.0.1:8000/v1",
        requester=lambda *a, **kw: (503, {}),
    )
    with pytest.raises(L2Unavailable, match="svg_http_status:503"):
        bad_client.extract(frame)

    with pytest.raises(L2Unavailable, match="unlimited_svg_unconfigured"):
        UnlimitedSvgClient().extract(frame)


def test_l2_unlimited_svg_to_l3_dual_image_pipeline(tmp_path):
    l2_client = UnlimitedSvgClient(
        base_url="http://127.0.0.1:8000/v1",
        output_mode="both",
        requester=lambda *a, **kw: (
            200,
            {"choices": [{"message": {"content": _SAMPLE_SVG}}]},
        ),
    )

    l3_requests: list[dict] = []

    def _l3_req(url: str, *, method: str = "GET", body=None, timeout_s: float = 30.0):
        l3_requests.append(body or {})
        return 200, {
            "choices": [{"message": {"content": "门口左上区域有一名穿红衣者与右下蓝色物品。"}}],
            "usage": {"prompt_tokens": 200, "completion_tokens": 24},
        }

    l3_backend = LocalOpenAIVisionBackend(
        "http://127.0.0.1:11434/v1",
        "qwen3.5:2b",
        requester=_l3_req,
    )

    def l2_runner(context):
        out = l2_client.extract(context["frames"][-1])
        struct = out["structure"]
        context["l2_svg_structure"] = struct
        context["l2_scope"] = {
            "backend": "unlimited-svg",
            "output_mode": "both",
            "svg_structure": struct,
        }
        if out.get("rendered") is not None:
            context.setdefault("model_crops", []).append({
                "image": out["rendered"],
                "kind": "svg_rendered",
            })
        return ()

    l2_runner.capabilities = UnlimitedSvgClient.capabilities

    db_path = tmp_path / "events.db"
    with EventStore(db_path):
        pass
    worker = UnderstandingWorker(str(db_path), provider=l3_backend, model_ref="ollama:qwen3.5:2b")
    pipeline = EnhancementPipeline(enabled=True, l2_runner=l2_runner)
    worker.enhancement = pipeline

    frame = np.full((360, 640, 3), 40, dtype=np.uint8)
    handoff = L1Handoff(
        event_id="evt-svg-1",
        camera_id="c1",
        run_id="r1",
        config_version="convergence-v1",
        frames=(frame,),
        boxes_px=(),
        labels=(),
        budget=L1Budget(max_frames=2, l2_budget_s=5.0),
    )
    item = {"stage": "onset", "evidence_refs": ()}
    with EventStore(db_path) as store:
        _l4_res, l2_summary, l3_text, _out = worker._run_layers(
            store,
            {"event_id": "evt-svg-1", "camera_id": "c1", "run_id": "r1"},
            "evt-svg-1",
            item,
            handoff,
            "描述画面：",
        )

    assert l2_summary is not None and l2_summary.used is True
    assert l2_summary.status == "ok"
    assert l3_text == "门口左上区域有一名穿红衣者与右下蓝色物品。"
    assert len(l3_requests) == 1
    content = l3_requests[0]["messages"][0]["content"]
    # Prompt contains L2 SVG geometric reference + 2 images (original + rendered SVG).
    assert "画面几何与颜色参考（Unlimited-SVG" in content[0]["text"]
    assert "附带一张 Unlimited-SVG 简化结构图" in content[0]["text"]
    image_parts = [p for p in content if p.get("type") == "image_url"]
    assert len(image_parts) == 2


def test_default_l2_is_unlimited_svg_validation_probe_and_settings(tmp_path):
    base = {
        "version": "0.3",
        "cameras": [{
            "id": "c1", "name": "前门", "enabled": True,
            "source": "0", "source_kind": "camera",
            "detector": {"engine": "none"}, "zones": [],
        }],
    }
    ok_venue = {
        **base,
        "l2": {
            "enabled": True,
            "base_url": "http://127.0.0.1:8000/v1",
            "model": "baidu/Unlimited-SVG",
            "output_mode": "both",
        },
    }
    assert validate_venue(ok_venue) == []
    assert validate_venue({**base, "l2": {"enabled": True, "base_url": "https://api.openai.com/v1"}})
    assert validate_venue({**base, "l2": {"enabled": True}})
    assert validate_venue({**base, "l2": {"enabled": True, "base_url": "http://127.0.0.1:8000/v1", "output_mode": "bad"}})

    # Default L2 backend routes to unlimited-svg; explicit relsgg remains supported.
    rt_svg = build_runtime(ok_venue, ok_venue["cameras"], event_db=str(tmp_path / "e1.db"))
    try:
        assert rt_svg.understanding.enhancement.l2_runner.backend_kind == "unlimited-svg"
    finally:
        rt_svg.store.close()

    relsgg_venue = {**base, "enhancement": {"enabled": True}, "l2": {"enabled": True, "backend": "relsgg"}}
    rt_rel = build_runtime(relsgg_venue, relsgg_venue["cameras"], event_db=str(tmp_path / "e2.db"))
    try:
        assert rt_rel.understanding.enhancement.l2_runner.backend_kind == "relsgg"
    finally:
        rt_rel.store.close()

    # Probe local engines discovers vLLM at :8000 cleanly alongside Ollama & llama.cpp
    def _opener(url: str, timeout_s: float):
        if "8000/v1/models" in url:
            return 200, {"data": [{"id": "baidu/Unlimited-SVG"}]}
        raise ConnectionRefusedError("closed")

    probed = probe_local_engines(opener=_opener)
    assert probed["any_available"] is True
    vllm = next(e for e in probed["engines"] if e["id"] == "vllm")
    assert vllm["available"] is True
    assert vllm["models"][0]["name"] == "baidu/Unlimited-SVG"
    assert vllm["models"][0]["vision_likely"] is True

    # Settings view & save roundtrip for L2 + hot disable
    cfg_path = tmp_path / "venue.json"
    cfg_path.write_text(json.dumps(ok_venue, ensure_ascii=False), encoding="utf-8")
    db_path = tmp_path / "wb.db"
    conn = connect(str(db_path))
    init_schema(conn)
    conn.close()
    st = WorkbenchState(str(db_path), config_path=str(cfg_path))
    st.runtime = rt_svg

    v0 = ui_api.settings_view(st)
    assert v0["l2"]["enabled"] is True
    assert v0["l2"]["output_mode"] == "both"
    assert v0["l2"]["base_url"] == "http://127.0.0.1:8000/v1"

    res_off, code_off = ui_api.save_settings(st, {"l2": {"enabled": False}})
    assert code_off == 200
    assert res_off["restart_required"] is False
    assert rt_svg.understanding.enhancement.l2_runner is None
