"""p3_pipeline.py —— 慢系统四层流水线（L1 → L2 → L3 → L4，顺序固定）。

旧顺序（已删除）是"v1 全景先落库 → 再补 L2 → 再补看裁图 → 再融合"，于是
每个事件会调用两次 L3（全景一次、裁图一次），L2 又跑在 L3 之后——它产出的
关系根本来不及进入理解，只能事后拼一段融合文本。那是"先发后补"，不是分层。

现在（用户定的顺序）：

    L1 交接（slow_path.L1Handoff）
      └─ 快系统没检测到东西 → 不进慢系统，直接短路
    L2 区分对象与关系（slow_path.L2Summary）
      └─ 产出结构化摘要交给 L3 的提示词；不可用/失败 → 降级为"L3 只看全景"
         并在记录里标明 L2 被跳过（绝不静默）
    L3 理解画面（**每个事件只调用一次模型**）
      └─ 全景关键帧 + L2 选出的裁图**一次**送进去，提示词里带 L2 摘要
    L4 整理并推送（L4Result）
      └─ 汇总 L1–L3 生成最终事件记录，只引用 event_evidence 与
         recording_refs，不复制图片；经通知通道推送**完整内容**而不只是事实

纪律：
- 每层失败都只降级、不伪造；降级原因进记录；
- 每层都报告自己的耗时，让"低消耗"可核对，而不是靠感觉；
- 本模块不认识模型、不认具体场景：L2/L3/L4 全部由调用方注入。
"""

from __future__ import annotations

import time

from .slow_path import (L1Budget, L1Handoff, L2_STATUSES, L2Summary,
                        SlowLayerTimeout, build_l1_handoff,
                        render_l2_for_prompt, summarize_l2)

#: `L1Budget`/`L1Handoff`/`L2Summary`/`L2_STATUSES` 从 slow_path 再导出：
#: 调用方只需认识一个模块，不必知道它们各自的归属。
__all__ = [
    "EnhancementPipeline",
    "EnhancementResult",
    "L1Budget",
    "L1Handoff",
    "L2Summary",
    "L2_STATUSES",
    "L4Result",
    "SlowLayerTimeout",
]


class EnhancementResult:
    """一次分层执行的结局（如实记录，便于审计）。"""

    __slots__ = ("step", "ok", "detail", "started_at", "finished_at",
                 "relations")

    def __init__(self, step, ok=None, detail=None):
        self.step = step
        self.ok = ok
        self.detail = detail
        self.started_at = time.time()
        self.finished_at = None
        self.relations = ()

    def finish(self, ok, detail=None):
        self.ok = ok
        self.detail = detail
        self.finished_at = time.time()
        return self

    @property
    def elapsed_ms(self):
        end = self.finished_at if self.finished_at is not None else time.time()
        return round((end - self.started_at) * 1000, 1)

    def as_dict(self):
        return {"step": self.step, "ok": self.ok, "detail": self.detail,
                "elapsed_ms": self.elapsed_ms}


class L4Result:
    """L4 的最终产出：**事件记录本体**（推送与落库用同一份）。

    只引用证据与录像区间（`evidence_refs`/`recording_refs`），不复制图片，
    也不新建文件——这是"产出小、不产生重复文件"的落点。
    """

    __slots__ = ("text", "summary", "version_id", "status", "items",
                 "evidence_refs", "recording_refs", "layers", "evaluation_only")

    def __init__(self, *, text, summary=None, version_id=None, status=None,
                 items=(), evidence_refs=(), recording_refs=(), layers=None,
                 evaluation_only=False):
        self.text = text
        self.summary = summary
        self.version_id = version_id
        self.status = status
        self.items = tuple(items or ())
        self.evidence_refs = tuple(evidence_refs or ())
        self.recording_refs = tuple(recording_refs or ())
        self.layers = dict(layers or {})
        self.evaluation_only = bool(evaluation_only)

    def as_dict(self):
        return {"text": self.text, "summary": self.summary,
                "version_id": self.version_id, "status": self.status,
                "items": [item if isinstance(item, dict)
                          else getattr(item, "as_dict", lambda: item)()
                          for item in self.items],
                "evidence_refs": list(self.evidence_refs),
                "recording_refs": list(self.recording_refs),
                "layers": dict(self.layers),
                "evaluation_only": self.evaluation_only}


class EnhancementPipeline:
    """慢系统的四层流水线（L1 由调用方构造，本类从 L2 开始跑）。

    构造参数（全部可选，缺省即"这一层不参与"，负责降级而不是报错）：
    - `l2_runner(context) -> 候选序列`：区分对象与关系；
    - `l3_runner(handoff, l2_summary) -> 描述文本`：理解画面（**只调一次**）；
    - `l4_fuser(context, relations) -> L4Result | str | None`：整理并推送。

    `enabled=False` 时整条链短路（保留给"A/B 对照只跑 L1"的场景）。
    """

    def __init__(self, *, l2_runner=None, l3_runner=None, l4_fuser=None,
                 enabled=True, evaluation_only=False):
        self.l2_runner = l2_runner
        self.l3_runner = l3_runner
        self.l4_fuser = l4_fuser
        self.enabled = bool(enabled)
        #: 评估模式：允许在证据门禁未通过时运行，仅用于对照测量。
        #: 产出的最终记录带 evaluation_only 标记，通知与告警不使用它。
        self.evaluation_only = bool(evaluation_only)
        self.attempts = []
        #: 拆图钩子 (context, relations) -> summary：L2 出关系后按关系裁图，
        #: 裁图（增强图只在内存）放进 context["model_crops"]。
        self.crop_hook = None

    # ---- 主流程 -------------------------------------------------------------

    def run(self, context):
        """跑完整条链；返回 (L4Result_or_None, attempts)。

        `context` 必须含 `l1`（L1Handoff）或能构造它的字段。L1 不成立
        （快系统这一轮什么都没看到）→ 立刻返回 (None, [])，不进慢系统。
        """
        attempts = []
        if not self.enabled:
            return None, attempts
        handoff = self._handoff(context)
        if handoff is None:
            return None, attempts
        if (self.l2_runner is None and self.l3_runner is None
                and self.l4_fuser is None):
            return None, attempts

        attempt = EnhancementResult("l1")
        attempts.append(attempt)
        context["l1"] = handoff
        attempt.finish(True, "frames=%d" % (handoff.frame_count(),))

        l2_summary = self._run_l2(context, handoff, attempts)
        context["l2_summary"] = l2_summary
        # 关系候选随摘要在下游同时可见：摘要（L2Relation）是给 L3 提示词用的
        # 人读视图，`l2_candidates` 保留**原始契约材料**供 L4 做身份/指纹
        # 校验——两者不能互相替代，L4 拿到包装对象会校验不出真实身份。
        context["l2_relations"] = l2_summary.relations

        l3_text = self._run_l3(context, handoff, l2_summary, attempts)
        if l3_text:
            context["l3_text"] = l3_text

        # L4 的职责是"整理 L1 到 L3 的内容"。L3 配了却失败了，就没有可整理
        # 的理解结论——这时不产最终记录（只把失败如实交给上层），而不是
        # 把 L1 的检测事实包装成"最终记录"再推一遍。
        if self.l3_runner is not None and not l3_text:
            self.attempts.extend(attempts)
            return None, attempts

        result = self._run_l4(context, l2_summary, attempts)
        self.attempts.extend(attempts)
        return result, attempts

    # ---- L1 ----------------------------------------------------------------

    @staticmethod
    def _handoff(context):
        """取或构造 L1 交接对象；不成立返回 None（不进慢系统）。"""
        existing = context.get("l1")
        if existing is not None:
            return existing if existing.ready() else None
        event = context.get("event") or {}
        frames = context.get("frames") or ()
        return build_l1_handoff(
            event_id=context.get("event_id") or event.get("event_id"),
            camera_id=context.get("camera_id") or event.get("camera_id"),
            run_id=event.get("run_id") or context.get("run_id"),
            config_version=context.get("config_version") or "convergence-v1",
            frames=frames,
            missing_frames=context.get("missing_frames") or (),
            observed_at=context.get("observed_at"),
            stage=context.get("stage") or "onset",
            observations=context.get("observations") or (),
            object_facts=context.get("object_facts") or (),
            boxes_px=context.get("l1_boxes_px") or (),
            labels=context.get("l1_labels") or (),
            confidences=context.get("l1_confidences") or (),
            priority=context.get("priority") or 0,
            budget=context.get("budget") or None,
            evidence_refs=context.get("evidence_refs") or ())

    # ---- L2 ----------------------------------------------------------------

    def _run_l2(self, context, handoff, attempts):
        """在 L3 **之前**跑 L2：产出对象与关系的结构化摘要。

        任何失败都降级为"L3 直接看全景"，并把 `skipped_*` 写进摘要——
        降级是允许的，静默降级不允许。
        """
        attempt = EnhancementResult("l2")
        attempts.append(attempt)
        labels = handoff.labels
        if self.l2_runner is None:
            attempt.finish(True, "disabled")
            return summarize_l2((), labels=labels, status="disabled",
                                detail="no_l2_runner")
        capability = self._l2_capability()
        requires_boxes = (
            capability.get("requires_boxes", True)
            if isinstance(capability, dict) else True
        )
        if requires_boxes and not labels:
            # 没有对象就没有关系可言：直接进 L3，不空跑一次模型。
            attempt.finish(True, "skipped_no_boxes")
            return summarize_l2((), labels=labels, status="skipped_no_boxes",
                                detail="no_detected_objects",
                                scope={"box_origin": "none",
                                       "n_boxes": 0})
        boxes = list(getattr(handoff, "boxes_px", ()) or ())
        # 第 78 轮：L2 拿到的框来自哪里必须随摘要落库（observation /
        # source_frame_record / none）。否则读库只看到「跑了 L2」而不知道
        # 框是观察取的还是源帧记录兜的。
        _box_origin = context.get("l1_box_origin") or (
            "observations" if boxes else "none")
        # 第 79 轮：回退来源的帧序号与它的 boxed_source 一并进摘要。
        _box_origin_seq = context.get("l1_box_origin_seq")
        _box_origin_boxed = context.get("l1_box_origin_boxed_source")
        # 只有**明确给了框**时才据此判定"关系对不足"（如 Unlimited-SVG 等无需框的后端跳过）。
        if requires_boxes and boxes and len(boxes) < 2:
            # 少于两个对象**不存在关系对**：模型从未被调用。这不是"跑过了、
            # 没有关系"（那是 empty），必须记成"输入不适用"，否则读记录的人
            # 会以为关系模型判断过"它们之间没有关系"（2026-11-15 实测该混淆）。
            attempt.finish(True, "skipped_insufficient_input")
            return summarize_l2(
                (), labels=labels, status="skipped_insufficient_input",
                detail="fewer_than_two_boxes:%d" % (len(boxes),),
                scope={"box_origin": _box_origin, "n_boxes": len(boxes),
                       "box_origin_seq": _box_origin_seq,
                       "box_origin_boxed_source": _box_origin_boxed})
        # 能力门控：关系模型只在 person 上训练过。画面里**一个 person 都没有**时
        # 调用它没有意义——它会给出不可信的三元组，或干脆空返回，后者会被误读成
        # "推理后无关系"。这里改为显式 `skipped_unsupported`：能力不支持，不是没关系。
        # 注意：只要有一个 person，就照旧调用（人物之间的关系仍然成立）。
        trained = capability.get("trained_classes") if capability else None
        if requires_boxes and isinstance(trained, (list, tuple)) and trained:
            present = {str(name).split("×")[0] for name in labels}
            if not (present & set(trained)):
                attempt.finish(True, "skipped_unsupported")
                return summarize_l2(
                    (), labels=labels, status="skipped_unsupported",
                    detail="no_supported_objects:%s" % (
                        ",".join(sorted(present))[:80],))
        started = time.monotonic()
        try:
            candidates = self._call_l2_with_budget(context, handoff.budget)
        except SlowLayerTimeout as exc:
            attempt.finish(False, "budget_exceeded")
            return summarize_l2((), labels=labels, status="skipped_budget",
                                detail=str(exc) or "l2_budget_exceeded",
                                elapsed_ms=_ms_since(started))
        except Exception as exc:  # noqa: BLE001
            # L2 模型缺失是"不可用"，与"推理出错"要分开记录。
            unavailable = type(exc).__name__ == "L2Unavailable"
            detail = ("unavailable:" + str(exc)[:120] if unavailable
                      else "error=" + type(exc).__name__)
            # 能力不支持 / 输入不足要走各自的 status，不能笼统记成"不可用"：
            # 否则读记录的人会以为"模型没装"，而实际是"模型不支持这些对象"。
            text = str(exc)
            if unavailable and "l2_unsupported" in text:
                attempt.finish(True, "skipped_unsupported")
                return summarize_l2(
                    (), labels=labels, status="skipped_unsupported",
                    detail=text[:120], elapsed_ms=_ms_since(started),
                    scope=context.get("l2_scope"))
            if unavailable and "l2_insufficient" in text:
                attempt.finish(True, "skipped_insufficient_input")
                return summarize_l2(
                    (), labels=labels, status="skipped_insufficient_input",
                    detail=text[:120], elapsed_ms=_ms_since(started),
                    scope=context.get("l2_scope"))
            attempt.finish(False, detail)
            return summarize_l2(
                (), labels=labels,
                status=("skipped_unavailable" if unavailable
                        else "skipped_failed"),
                detail=detail, elapsed_ms=_ms_since(started))
        relations = tuple(candidates or ())
        attempt.relations = relations
        # 原始候选另存一份：L4 的材料身份/指纹校验要用契约原始形状。
        context["l2_candidates"] = relations
        # 带上支持范围：L3 需要知道哪些对象的关系没算过（第 13 轮交接）。
        # 第 78 轮：跑成功这条路径也要带框来源（scope 可能已由 runner 给值，
        # 这里只**补**键，不覆盖既有 scope 内容）。
        _scope = dict(context.get("l2_scope") or {})
        _scope.setdefault("box_origin", _box_origin)
        _scope.setdefault("n_boxes", len(boxes))
        _scope.setdefault("box_origin_seq", _box_origin_seq)
        _scope.setdefault("box_origin_boxed_source", _box_origin_boxed)
        svg_struct = context.get("l2_svg_structure")
        if svg_struct is not None:
            summary = summarize_l2(
                relations,
                labels=labels,
                status="ok",
                detail="svg_regions=%d" % (len(svg_struct.get("regions") or ()),),
                elapsed_ms=_ms_since(started),
                scope=_scope,
            )
            attempt.finish(True, "svg_regions=%d" % (len(svg_struct.get("regions") or ()),))
            return summary
        summary = summarize_l2(relations, labels=labels,
                               elapsed_ms=_ms_since(started),
                               scope=_scope)
        # L2 → 拆图：裁图只在内存里给 L3，占的是 L3 的同一轮调用。
        self._crop_for_l3(context, relations, summary, attempts)
        # "跑成功但没看到关系"是正常结局（empty），不是失败；但"跑成功、
        # 给了关系、却在适配时被全部丢弃"必须留痕——否者读的人会以为
        # L2 判断"画面里没有关系"。
        detail = "relations=%d" % (len(relations),)
        if candidates and not relations:
            detail += ";dropped_invalid"
            self._record_failure(context, "l2", "candidates_dropped")
        attempt.finish(True, detail)
        return summary

    def _l2_capability(self):
        """取关系模型的能力声明；拿不到返回 None（不猜、不假设通用）。"""
        runner = self.l2_runner
        for target in (getattr(runner, "adapter", None), runner,
                       getattr(runner, "model", None)):
            if target is None:
                continue
            getter = getattr(target, "capabilities", None)
            if callable(getter):
                try:
                    value = getter()
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(value, dict):
                    return value
        return None

    def _call_l2_with_budget(self, context, budget):
        """按 L1 预算调用 L2；设了上限就**有界等待**，超时如实报失败。

        L2 的调用无法中止（模型线程已发出）：超时只代表"本轮不再等它"，
        不代表它已被取消——所以措辞用"超出预算"，不用"已取消"。
        """
        limit = getattr(budget, "l2_budget_s", None)
        if not limit:
            return self.l2_runner(context)
        import threading
        holder = {}

        def work():
            try:
                holder["value"] = self.l2_runner(context)
            except BaseException as exc:  # noqa: BLE001
                holder["error"] = exc

        thread = threading.Thread(target=work, name="slow-l2", daemon=True)
        thread.start()
        thread.join(limit)
        if thread.is_alive():
            raise SlowLayerTimeout("l2_budget_exceeded:%.1fs" % (limit,))
        if "error" in holder:
            raise holder["error"]
        return holder.get("value")

    def _crop_for_l3(self, context, relations, summary, attempts):
        """按 L2 关系裁图（内存图），把裁图数写回摘要供 L3 一并送模型。"""
        hook = self.crop_hook or context.get("crop_hook")
        if hook is None or not relations:
            return
        attempt = EnhancementResult("crop")
        attempts.append(attempt)
        crops = context.setdefault("model_crops", [])
        try:
            hook(context, relations)
        except Exception as exc:  # noqa: BLE001
            attempt.finish(False, "error=%s:%s" % (type(exc).__name__,
                                                   str(exc)[:120]))
            return
        images = tuple(item for item in (crops or ())
                       if item.get("image") is not None)
        budget_limit = max(1, int(getattr(context["l1"].budget,
                                          "max_crops", 1) or 1))
        used = images[:budget_limit]
        context["model_crops"] = list(used)
        summary.crop_count = len(used)
        summary.crop_refs = tuple(item.get("evidence_id") for item in used
                                  if item.get("evidence_id"))
        attempt.finish(True, "crops=%d" % (len(used),))

    # ---- L3 ----------------------------------------------------------------

    def _run_l3(self, context, handoff, summary, attempts):
        """理解画面：**每个事件只调用一次模型**（全景帧 + L2 裁图一次给）。

        旧实现是"全景先调一次 → 裁图再补调一次"，同一事件两次买单，而且
        第二次的结果只能事后拼接。现在把 L2 摘要与裁图都放进**同一次**
        调用的提示词与帧列表里。
        """
        if self.l3_runner is None:
            return None
        attempt = EnhancementResult("l3")
        attempts.append(attempt)
        # 第 53 轮：把**完整裁图条目**（含 crop_id/区域/来源）传下去。
        # 只传裸图会让"这张图是从哪一帧哪块区域裁的"在流水线边界丢失，
        # 请求清单就只能记成无来源图片。
        extra_frames = tuple(context.get("model_crops") or ())
        context["l2_prompt"] = render_l2_for_prompt(summary)
        context["l2_skipped"] = not summary.used
        try:
            reuse = context.get("l3_reuse")
            reused = reuse(handoff, summary, extra_frames) if callable(reuse) else None
            if reused is not None:
                if not isinstance(reused, dict) or not reused.get("text"):
                    raise ValueError("invalid_l3_reuse")
                context["l3_reuse_result"] = reused
                text = reused["text"]
            else:
                text = self.l3_runner(handoff, summary, extra_frames)
        except Exception as exc:  # noqa: BLE001
            detail = "error=%s:%s" % (type(exc).__name__, str(exc)[:120])
            attempt.finish(False, detail)
            # L3 失败不能悄悄消失：作为失败材料交给 L4，最终记录会被标成
            # 材料不全（"没看到"与"没算出来"必须能区分）。
            self._record_failure(context, "l3", type(exc).__name__,
                                 str(exc)[:120])
            return None
        if not isinstance(text, str) or not text.strip():
            attempt.finish(False, "empty")
            self._record_failure(context, "l3", "empty_output")
            return None
        detail = ("reused_pattern" if context.get("l3_reuse_result")
                  else "crops=%d" % (len(extra_frames),))
        if not summary.used:
            detail += ";l2=" + str(summary.status)
        attempt.finish(True, detail)
        return text.strip()

    # ---- L4 ----------------------------------------------------------------

    @staticmethod
    def _record_failure(context, source, code, detail=""):
        """把失败登记成 L4 的失败材料（有界，不无限堆）。"""
        failures = context.setdefault("failures", [])
        entry = {"source": source, "code": code}
        if detail:
            entry["detail"] = detail
        if entry not in failures and len(failures) < 16:
            failures.append(entry)


    def _run_l4(self, context, summary, attempts):
        """汇总 L1–L3 生成最终事件记录；不复制图片，只引用证据与录像区间。"""
        if self.l4_fuser is None:
            return None
        attempt = EnhancementResult("l4")
        attempts.append(attempt)
        # L4 优先用原始契约候选（身份/指纹可校验）；没有时退回 L2 摘要里
        # 的人读关系，但那种形状过不了身份校验——如实降级而不是假装通过。
        relations = context.get("l2_candidates")
        if relations is None:
            relations = summary.relations
        try:
            produced = self.l4_fuser(context, relations)
        except Exception as exc:  # noqa: BLE001
            attempt.finish(False, "error=" + type(exc).__name__)
            return None
        result = self._as_l4_result(produced, context, summary)
        if result is None:
            attempt.finish(False, "no_result")
            return None
        attempt.finish(True, "merged")
        return result

    def _as_l4_result(self, produced, context, summary):
        """归一化 L4 产出：L4Result 原样用；字符串包装成最小记录。

        融合函数返回 `None`/空串表示"没有可整理的结论"，不是错误——
        但要如实记成 no_result，不能当作已融合。
        """
        if produced is None:
            return None
        if isinstance(produced, L4Result):
            result = produced
        else:
            text = produced if isinstance(produced, str) else str(produced)
            if not text.strip():
                return None
            result = L4Result(text=text.strip())
        if not result.text:
            return None
        result.evaluation_only = bool(self.evaluation_only)
        result.layers = dict(result.layers or {})
        result.layers.setdefault("l1", context["l1"].as_dict())
        result.layers.setdefault("l2", summary.as_dict())
        result.layers.setdefault("l3", {"text": context.get("l3_text")})
        if context.get("l3_reuse_result"):
            result.layers["l3"] = {
                "text": context.get("l3_text"), "source": "reused_pattern",
                "source_event_id": context["l3_reuse_result"].get("source_event_id"),
                "confirmed_at": context["l3_reuse_result"].get("confirmed_at"),
                "material_fingerprint": context["l3_reuse_result"].get("material_fingerprint"),
                "model_calls": 0}
        if not result.evidence_refs:
            result.evidence_refs = tuple(context.get("evidence_refs") or ())
        if not result.recording_refs:
            result.recording_refs = tuple(context.get("recording_refs") or ())
        return result


def _ms_since(started):
    return round((time.monotonic() - started) * 1000, 1)