"""L3 reuse must happen after L2 and before L4."""
from scam.p3_pipeline import EnhancementPipeline, L4Result
from scam.slow_path import build_l1_handoff


def test_l3_reuse_keeps_layer_order_without_model_call():
    calls = []
    pipeline = EnhancementPipeline(
        l2_runner=lambda ctx: calls.append("l2") or [],
        l3_runner=lambda handoff, summary, frames: calls.append("model") or "fresh",
        l4_fuser=lambda ctx, relations: calls.append("l4") or L4Result(text=ctx["l3_text"]))
    handoff = build_l1_handoff(event_id="e", camera_id="c", run_id="r",
                               config_version="v", frames=[object()],
                               object_facts=["object×1"], labels=["object"])
    context = {"l1": handoff,
               "l3_reuse": lambda h, s, f: calls.append("reuse") or {
                   "text": "confirmed experience", "source_event_id": "source"}}
    result, attempts = pipeline.run(context)
    assert calls == ["l2", "reuse", "l4"]
    assert context["l3_reuse_result"]["source_event_id"] == "source"
    assert result.layers["l3"]["source"] == "reused_pattern"
    assert [a.step for a in attempts] == ["l1", "l2", "l3", "l4"]
