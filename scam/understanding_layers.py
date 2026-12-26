"""understanding_layers.py —— L2 → L3 → L4 增强层执行与末端重选复用。"""

from __future__ import annotations

import hashlib
import json

from .bounded_cache import LRUCounter
from .event_store import EventStore
from .l1_material import (
    FrameFact,
    build_coverage_package,
    build_request_manifest,
    match_source_frame,
    render_coverage_prompt_note,
)
from .p4_habituation import (layer_pattern_key, motion_grid_signature,
                             pattern_key, scene_baseline_hash)
from .experience import can_reuse, fact_signature
from .slow_path import render_l2_for_prompt
from .understanding_handoff import (
    _boxes_from_observations,
    _estimate_call_cost,
    _evidence_meta,
    _evidence_sha256,
    _render_gaps_for_prompt,
)


class UnderstandingLayersMixin:
    """为 UnderstandingWorker 提供 L2→L3→L4 分层推理与成本/降级留痕能力。"""

    L3_PROMPT = (
        "{instruction}画面里可能不止一处细节值得看，"
        "请一并说明这些人或物之间在做什么。"
        "看不清就说看不清，不要猜测。")

    def _effective_budget(self):
        """本轮实际预算：流水线配置优先，其次 worker 默认。"""
        return getattr(getattr(self, "enhancement", None), "budget",
                       None) or self.l1_budget

    def _apply_coverage_compaction(self, upstream_records, *, ledger=None,
                                   event_id=None):
        """启用覆盖保证压缩时，按真实块级变化裁图并登记任何超预算缺口。"""
        budget = self.l1_budget
        if not getattr(budget, "coverage_compaction", False):
            return None
        if not upstream_records or len(upstream_records) < 2:
            return None
        package = build_coverage_package(upstream_records, budget=budget)
        dropped = package.get("dropped_regions") or []
        if dropped and ledger is not None and callable(getattr(self, "record_gap", None)):
            self.record_gap(
                event_id,
                ledger,
                kind="change_region_budget_gap",
                detail={
                    "dropped_count": len(dropped),
                    "regions_total": package.get("regions_total", 0),
                    "regions_covered": package.get("regions_covered", 0),
                    "dropped_regions": dropped[:8],
                },
            )
        return package

    def _record_reselect(self, upstream, kept, report, *, stage):
        """把 L3 末端重选的淘汰幂等记进事件账目。"""
        if not report:
            return
        dropped = report.get("dropped") or ()
        if not dropped or not report.get("n_seen"):
            return
        seen = getattr(self, "_reselect_seen", None)
        if seen is None:
            seen = LRUCounter(2048)
            self._reselect_seen = seen
        key = (str(getattr(self, "_l3_event_id", None) or ""),
               str(stage),
               tuple(str(getattr(r, "frame_id", None)) for r in upstream or ()),
               tuple(str(getattr(r, "frame_id", None)) for r in kept or ()),
               int(report.get("n_seen") or 0))
        if key in seen:
            return
        seen[key] = 1
        ledger = getattr(self, "_l3_event_ledger", None)
        if ledger is None:
            with self._lock:
                self._stats["reselect_unattributed"] = (
                    self._stats.get("reselect_unattributed", 0) + 1)
            return
        event_id = getattr(self, "_l3_event_id", None)
        self._ledger_append(event_id, ledger, stage="l3_reselect",
                            report=report, kept_frames=kept)

    def _event_history_text(self, handoff, *, limit=6):
        """取这条事件到目前为止的分段描述，拼成给模型看的过程记录。

        只取最近 limit 段：模型上下文有限，把整条事件全塞进去既浪费
        钱也会稀释重点；最近几段足以让它知道"刚才在做什么"。
        拿不到（首次调用、无描述）时返回空串，不占提示词。
        """
        store = getattr(self, "_store_for_history", None)
        event_id = getattr(handoff, "event_id", None)
        if event_id is None:
            event = getattr(handoff, "event", None)
            if isinstance(event, dict):
                event_id = event.get("event_id")
        if store is None or not event_id:
            return ""
        try:
            versions = list(store.description_versions(str(event_id)))
        except Exception:  # noqa: BLE001
            return ""
        if not versions:
            return ""
        lines = []
        for item in versions[-limit:]:
            text = str(item["text"] or "").strip()
            if text:
                lines.append("- " + text)
        if not lines:
            return ""
        return ("这条事件之前已经记录过：\n" + "\n".join(lines)
                + "\n请结合上面的过程，只描述此刻新发生的变化。")

    def _l3_runner(self, handoff, summary, extra_frames):
        """L3 层：读当前帧 + 事件到目前为止的过程记录，产出这一段的描述。

        每次调用只送两帧（前帧 + 当前帧）控制成本；事件级上下文靠
        之前写下的分段描述带进来，而不是靠多塞图片。
        """
        # 事件历史来自同一个库；handoff 上拿不到就退回实例属性。
        if getattr(self, "_store_for_history", None) is None:
            self._store_for_history = getattr(handoff, "store", None)
        limit = max(1, int(getattr(self.l1_budget, "max_frames", 3) or 3))
        upstream_records = list(getattr(handoff, "frame_records", ()) or ())
        stage = getattr(handoff, "stage", "onset")
        if upstream_records and len(upstream_records) == len(handoff.frames):
            kept_records, _reselect = self._select_frame_facts(
                upstream_records, [], limit=limit, stage=stage, keep_report=True)
            self._record_reselect(upstream_records, kept_records,
                                  _reselect, stage=stage)
            panorama_records = list(kept_records)
            panorama = [record.frame for record in panorama_records]
        else:
            panorama = self._select_frames(
                list(handoff.frames), [], limit=limit,
                facts=tuple(getattr(handoff, "object_facts", ()) or ()),
                stage=stage)
            panorama_records = [FrameFact(frame) for frame in panorama]

        crop_items = [
            item if isinstance(item, dict) else {"image": item}
            for item in (extra_frames or ())
            if isinstance(item, dict) or item is not None
        ]
        is_svg_rendered = bool(
            crop_items and crop_items[0].get("kind") == "svg_rendered"
        )
        crops = [self._fit_crop(item.get("image")) for item in crop_items]
        selected_crops = crops[:1] if panorama else []
        coverage_pkg = None
        if (getattr(self.l1_budget, "coverage_compaction", False)
                and upstream_records and len(upstream_records) >= 2):
            coverage_pkg = self._apply_coverage_compaction(
                upstream_records,
                ledger=getattr(self, "_l3_event_ledger", None),
                event_id=getattr(self, "_l3_event_id", None))

        if coverage_pkg is not None:
            sent_records = list(coverage_pkg["panorama_records"])
            change_crops = list(coverage_pkg["crop_entries"])
            if is_svg_rendered and selected_crops:
                parent = (upstream_records[-1] if upstream_records
                          else (sent_records[-1] if sent_records else None))
                first_crop = crop_items[0] if crop_items else {}
                svg_spec = {
                    "image": selected_crops[0],
                    "parent": parent,
                    "region": (first_crop.get("region_px")
                               or first_crop.get("region_norm")),
                    "evidence_id": first_crop.get("evidence_id"),
                    "evidence_sha256": first_crop.get("evidence_sha256"),
                }
                crop_specs = change_crops + [svg_spec]
            else:
                crop_specs = change_crops
            frames = ([r.frame for r in sent_records]
                      + [c["image"] for c in crop_specs])
        elif selected_crops:
            parent = (upstream_records[-1] if upstream_records
                      else (panorama_records[-1] if panorama_records else None))
            first_crop = crop_items[0] if crop_items else {}
            if is_svg_rendered:
                frames = list(panorama) + list(selected_crops)
                sent_records = list(panorama_records)
            else:
                frames = list(panorama[:-1]) + list(selected_crops)
                sent_records = panorama_records[:-1]
            crop_specs = [{
                "image": selected_crops[0],
                "parent": parent,
                "region": (first_crop.get("region_px")
                           or first_crop.get("region_norm")),
                "evidence_id": first_crop.get("evidence_id"),
                "evidence_sha256": first_crop.get("evidence_sha256"),
            }]
        else:
            frames = list(panorama)
            sent_records = panorama_records
            crop_specs = []

        if any(s.get("evidence_id") and not s.get("evidence_sha256")
               for s in crop_specs):
            try:
                with EventStore(self.event_db) as _store:
                    for _spec in crop_specs:
                        eid = _spec.get("evidence_id")
                        if not eid:
                            continue
                        if not _spec.get("evidence_sha256"):
                            _spec["evidence_sha256"] = _evidence_sha256(_store, eid)
                        _meta = _evidence_meta(_store, eid)
                        if _meta:
                            _spec["evidence_pixel_sha256"] = _meta.get("pixel_sha256")
                            _spec["evidence_pixel_shape"] = _meta.get("pixel_shape")
            except Exception:  # noqa: BLE001
                pass

        request_manifest = build_request_manifest(
            sent_records, crop_specs, upstream_records=upstream_records)
        self._last_request_manifest = request_manifest
        prompt = self.L3_PROMPT.format(instruction=self._current_prompt(handoff))
        # 把这条事件**到目前为止的过程记录**带给模型。
        # 每次只看当前两帧时，模型只能说出"这一刻是什么"——它不知道三十秒
        # 前发生过什么，也就判断不出"现在是新情况还是同一件事的延续"。
        # 把已写下的分段描述按时间串进提示词，模型就在读一条进行中的时间线，
        # 而不是一堆彼此无关的单帧。上下文就是这里的"记忆"。
        _history = self._event_history_text(handoff)
        if _history:
            prompt += " " + _history
        _cov_note = (render_coverage_prompt_note(coverage_pkg)
                     if coverage_pkg is not None else "")
        if _cov_note:
            prompt += " " + _cov_note
        _gap_note = _render_gaps_for_prompt(getattr(self, "_l3_event_ledger", None))
        if _gap_note:
            prompt += _gap_note
            self._last_gap_note = _gap_note
        l2_text = render_l2_for_prompt(summary)
        if l2_text:
            prompt += " " + l2_text
        elif summary is not None and not summary.used:
            prompt += " （对象关系分析这一步没跑成，请直接按画面判断。）"
        if is_svg_rendered and selected_crops:
            prompt += " 附带一张 Unlimited-SVG 简化结构图，请结合原图一起判断。"

        if coverage_pkg is not None:
            self._last_l3_cost = _estimate_call_cost(
                prompt, frames, self.model_ref,
                crops=len(coverage_pkg["crop_entries"]),
                saved_frames=coverage_pkg["skipped_static_frames"],
                compacted=True)
        else:
            self._last_l3_cost = _estimate_call_cost(
                prompt, frames, self.model_ref, crops=len(selected_crops))
        self._last_l3_fingerprint = self._l3_material_fingerprint(
            handoff, summary, frames, prompt)
        result = self._call_model_once(
            prompt, frames, frames_meta=request_manifest["images"])
        text = self._extract_text(result)
        if not text:
            raise ValueError("empty_description")
        self._last_model_output = result
        self._last_model_output_event = getattr(self, "_l3_event_id", None)
        return text

    def _l3_material_fingerprint(self, handoff, summary, frames, prompt):
        """当前 L3 输入的精确指纹（version 2）。"""
        import numpy as np
        frame_ids = []
        for frame in frames:
            array = np.asarray(frame)
            frame_ids.append({
                "shape": array.shape,
                "dtype": str(array.dtype),
                "sha256": hashlib.sha256(array.tobytes()).hexdigest(),
            })
        material = {
            "version": 2,
            "prompt": prompt,
            "model_ref": self.model_ref,
            "config_version": self.config_version,
            "endpoint": getattr(self, "endpoint_ref", None),
            "stage": getattr(handoff, "stage", None),
            "facts": list(handoff.object_facts),
            "l2_status": summary.status,
            "l2_detail": summary.detail,
            "l2_objects": list(summary.objects),
            "l2_relations": [r.as_dict() for r in summary.relations],
            "l2_crop_count": summary.crop_count,
            "l2_prompt": render_l2_for_prompt(summary),
            "frames": frame_ids,
        }
        return hashlib.sha256(
            json.dumps(material, sort_keys=True, ensure_ascii=False,
                       default=str).encode("utf-8")
        ).hexdigest()

    def _reuse_l3(self, event, handoff, summary, extra_frames):
        """按严格 L3 材料指纹尝试复用已人工确认的习惯化条目。"""
        cache = getattr(self, "habituation", None)
        if cache is None or not handoff.frames:
            return None
        limit = max(1, int(getattr(self.l1_budget, "max_frames", 3) or 3))
        panorama = self._select_frames(
            list(handoff.frames), [], limit=limit,
            facts=tuple(getattr(handoff, "object_facts", ()) or ()),
            stage=getattr(handoff, "stage", "onset"))
        _crop_images = [
            item.get("image") if isinstance(item, dict) else item
            for item in (extra_frames or ())
            if (isinstance(item, dict) and item.get("image") is not None)
            or (not isinstance(item, dict) and item is not None)
        ]
        crops = [self._fit_crop(image) for image in _crop_images]
        selected = crops[:1] if panorama else []
        frames = list(panorama[:-1]) + selected if selected else list(panorama)
        prompt = self.L3_PROMPT.format(instruction=self._current_prompt(handoff))
        _gap_note = _render_gaps_for_prompt(getattr(self, "_l3_event_ledger", None))
        if _gap_note:
            prompt += _gap_note
            self._last_gap_note = _gap_note
        l2_text = render_l2_for_prompt(summary)
        if l2_text:
            prompt += " " + l2_text
        elif not summary.used:
            prompt += " （对象关系分析这一步没跑成，请直接按画面判断。）"
        fingerprint = self._l3_material_fingerprint(handoff, summary, frames, prompt)
        classes = tuple(str(f).split("×")[0] for f in handoff.object_facts
                        if isinstance(f, str))
        base_key = pattern_key(
            camera_id=event["camera_id"],
            baseline_hash=scene_baseline_hash(handoff.frames[-1]),
            grid_signature=motion_grid_signature([]),
            classes=classes,
            model_ref=self.model_ref)
        hit = cache.get(layer_pattern_key(base_key, fingerprint))
        if not hit or not hit.get("source_event_id") or not hit.get("confirmed_at"):
            return None
        if not can_reuse(hit, signature=fact_signature(None, handoff.object_facts)):
            return None
        self._last_l3_fingerprint = fingerprint
        self._last_l3_reuse = {
            "source": "reused_pattern",
            "source_event_id": hit["source_event_id"],
            "confirmed_at": hit["confirmed_at"],
            "material_fingerprint": fingerprint,
            "model_calls": 0,
        }
        self._last_l3_cost = {
            "images": 0, "crops": 0,
            "text_tokens_est": 0, "image_tokens_est": 0,
            "token_basis": "no_model_call",
        }
        with self._lock:
            self._stats["habituation_hits"] = (
                self._stats.get("habituation_hits", 0) + 1)
        return {"text": hit["text"], **self._last_l3_reuse}

    def _current_prompt(self, handoff=None):
        """本轮提示词（策略层/结构化/对象事实已在 _understand 里组装好）。"""
        return getattr(self, "_prompt_for_run", None) or self.prompt

    def _resolve_l2_boxes(self, handoff):
        """为 L2 提取同源帧对象框，必要时按源帧记录与批次内多框帧有序回退。"""
        _l1_records = list(getattr(handoff, "frame_records", ()) or ())
        _object_obs = [o for o in (handoff.observations or ())
                       if isinstance(o, dict) and o.get("kind") == "object"]
        _l2_match = None
        _l2_frame = None
        for _record in reversed(_l1_records):
            _try = match_source_frame(
                _object_obs,
                camera_id=handoff.camera_id,
                run_id=handoff.run_id,
                observed_at=getattr(_record, "observed_at", None),
                capture_batch=getattr(_record, "capture_batch", None),
                frame_seq=getattr(_record, "frame_seq", None))
            if _try["status"] == "matched":
                _l2_match = _try
                _l2_frame = getattr(_record, "frame", None)
                break
        if _l2_match is not None and _l2_frame is None:
            _l2_frame = handoff.frames[-1] if handoff.frames else None
        if _l2_match is not None:
            boxes, labels, confidences = _boxes_from_observations(
                _l2_match["observations"], _l2_frame)
        else:
            boxes, labels, confidences = [], [], []

        _box_origin = "observations" if boxes else "none"
        if not boxes and _l2_match is not None:
            _target_ms = (_l2_match.get("target_ms")
                          if isinstance(_l2_match, dict) else None)
            for _rec in reversed(_l1_records):
                _rec_boxes = tuple(getattr(_rec, "boxes_px", ()) or ())
                if not _rec_boxes:
                    continue
                if getattr(_rec, "observed_at", None) is not None and _target_ms is not None:
                    try:
                        _rec_ms = int(round(float(_rec.observed_at) * 1000.0))
                    except (TypeError, ValueError):
                        _rec_ms = None
                    if _rec_ms != int(_target_ms):
                        continue
                boxes = list(_rec_boxes)
                labels = list(getattr(_rec, "labels", ()) or ())
                confidences = list(getattr(_rec, "confidences", ()) or ())
                _box_origin = (getattr(_rec, "box_source", None)
                               or "source_frame_record")
                break
            else:
                _box_origin = "observations"

        _obs_box_count = len(boxes)
        _box_origin_seq = None
        _box_origin_boxed = None
        if len(boxes) < 2:
            _best = None
            for _rec in _l1_records:
                _rb = tuple(getattr(_rec, "boxes_px", ()) or ())
                if len(_rb) < 2 or len(_rb) <= len(boxes):
                    continue
                if _best is None or len(_rb) > len(_best[0]):
                    _best = (_rb, _rec)
            if _best is not None:
                boxes = list(_best[0])
                labels = list(getattr(_best[1], "labels", ()) or ())
                confidences = list(getattr(_best[1], "confidences", ()) or ())
                _box_origin_seq = getattr(_best[1], "frame_seq", None)
                _box_origin_boxed = getattr(_best[1], "boxed_source", None)
                _box_origin = "batched_source_frame:%s%s" % (
                    _box_origin_seq if _box_origin_seq is not None else "?",
                    ("+" + str(_box_origin_boxed)) if _box_origin_boxed else "")
                _cnt = getattr(self, "_l2_box_fallback_counters", None)
                if _cnt is not None:
                    _cnt["l2_box_fallback"] = _cnt.get("l2_box_fallback", 0) + 1
                    _cnt["l2_box_fallback_obs_boxes"] = (
                        _cnt.get("l2_box_fallback_obs_boxes", 0)
                        + max(0, _obs_box_count))
        if len(boxes) != _obs_box_count:
            try:
                handoff.boxes_px = tuple(boxes or ())
                handoff.labels = tuple(labels or ())
                handoff.confidences = tuple(confidences or ())
            except AttributeError:
                pass
        return (boxes, labels, confidences, _box_origin,
                _box_origin_seq, _box_origin_boxed)

    def _run_layers(self, store, event, event_id, item, handoff, prompt):
        """跑 L2 → L3 → L4；返回 (l4_result, l2_summary, l3_text, model_output)。"""
        self._prompt_for_run = prompt
        self._last_model_output = None
        self._last_model_output_event = None
        pipeline = self.enhancement
        if handoff is None or not handoff.ready():
            return None, None, None, None
        self.l1_budget = self._effective_budget()
        # L3 需要读事件已有的分段描述来获得上下文，这里把库留在实例上。
        self._store_for_history = store
        (boxes, labels, confidences, _box_origin,
         _box_origin_seq, _box_origin_boxed) = self._resolve_l2_boxes(handoff)
        context = {
            "event_id": event_id,
            "event": dict(event) if event is not None else {},
            "observations": list(handoff.observations),
            "frames": list(handoff.frames),
            "object_facts": list(handoff.object_facts),
            "stage": item.get("stage", "onset"),
            "store": store,
            "l1_boxes_px": boxes,
            "l1_labels": labels,
            "l1_confidences": confidences,
            "l1_box_origin": _box_origin,
            "l1_box_origin_seq": _box_origin_seq,
            "l1_box_origin_boxed_source": _box_origin_boxed,
            "camera_id": handoff.camera_id,
            "model_ref": self.model_ref,
            "crop_hook": getattr(self, "crop_hook", None),
            "config_version": self.config_version,
            "evidence_refs": tuple(handoff.evidence_refs),
            "recording_refs": self._recording_refs_of(store, event_id),
            "l1": handoff,
            "l3_reuse": lambda h, s, f: self._reuse_l3(event, h, s, f),
        }
        if getattr(pipeline, "l3_runner", None) is None:
            pipeline.l3_runner = self._l3_runner
        try:
            result, attempts = pipeline.run(context)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._stats["last_error"] = "layers:" + type(exc).__name__
            return None, None, None, None
        with self._lock:
            if attempts:
                self._stats["enhanced"] = (
                    self._stats.get("enhanced", 0) + len(attempts))
            for attempt in attempts or ():
                if attempt.ok is False and attempt.step in ("crop", "l3"):
                    self._stats["last_error"] = "%s:%s" % (
                        attempt.step, attempt.detail)
        summary = context.get("l2_summary")
        l3_text = context.get("l3_text")
        model_output = self._last_model_output
        self._last_layer_timings = {
            attempt.step: attempt.elapsed_ms
            for attempt in attempts or () if attempt.finished_at is not None}
        if l3_text and model_output is None and self._last_l3_reuse is None:
            model_output = {"text": l3_text}
        return result, summary, l3_text, model_output

    @staticmethod
    def _recording_refs_of(store, event_id):
        """事件已登记的录像区间（只引用，不复制文件）。"""
        try:
            return tuple(row["ref_id"] for row in store.recording_refs_of(event_id))
        except Exception:  # noqa: BLE001
            return ()

    def _layer_payload(self, handoff, summary):
        """分层记录：哪几层参与、L2 是否被跳过以及成本与耗时。"""
        payload = {
            "l1": (handoff.as_dict() if handoff is not None else None),
            "l2": (summary.as_dict() if summary is not None else None),
            "l3_calls": 0 if self._last_l3_reuse else 1,
        }
        _gap_note = getattr(self, "_last_gap_note", None)
        if _gap_note:
            payload["l3_gap_note"] = str(_gap_note)
        _retention_degraded = getattr(self, "retention_degraded", None)
        if _retention_degraded:
            payload["material_retention_degraded"] = str(_retention_degraded)
        cost = getattr(self, "_last_l3_cost", None)
        if isinstance(cost, dict):
            payload["l3"] = dict(cost)
        timings = getattr(self, "_last_layer_timings", None)
        if timings:
            payload["timings_ms"] = dict(timings)
        if summary is not None and not summary.used:
            payload["l2_skipped"] = True
            payload["l2_skip_reason"] = summary.status
        elif summary is None:
            payload["l2_skipped"] = True
            payload["l2_skip_reason"] = "layers_not_run"
        return payload
