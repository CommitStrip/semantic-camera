"""win11_l2_backend.py —— RelateAnything 本机关系模型适配器（离线惰性加载 + 超时保护）。"""

from __future__ import annotations

import concurrent.futures
import hashlib
import importlib
import os
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from scam.win11_l2_contract import (
    AdapterIsolated,
    L2RelationModel,
    ModelUnavailable,
)

__all__ = [
    "RelateAnythingAdapter",
    "ModelUnavailable",
    "AdapterIsolated",
    "InferTimeout",
    "InferFailed",
    "INFER_TIMEOUT_S_DEFAULT",
    "LOAD_TIMEOUT_S_DEFAULT",
]

INFER_TIMEOUT_S_DEFAULT = 10.0
LOAD_TIMEOUT_S_DEFAULT = 60.0

_BACKEND_CODES = frozenset({
    "model_unavailable", "backend_isolated", "timeout", "infer_failed",
    "load_timeout",
})


class InferTimeout(TimeoutError):
    code = "timeout"


class InferFailed(RuntimeError):
    code = "infer_failed"


def _git_short_code(repo_abs: str) -> str:
    git_path = os.path.join(repo_abs, ".git")
    try:
        if os.path.isfile(git_path):
            with open(git_path, "r", encoding="utf-8", errors="ignore") as f:
                line = f.readline().strip()
            if line.startswith("gitdir:"):
                git_path = os.path.normpath(
                    os.path.join(repo_abs, line.split(":", 1)[1].strip()))
        head_file = os.path.join(git_path, "HEAD")
        with open(head_file, "r", encoding="utf-8", errors="ignore") as f:
            head = f.read().strip()
        if head.startswith("ref:"):
            ref_file = os.path.join(git_path, head.split(":", 1)[1].strip())
            if os.path.isfile(ref_file):
                with open(ref_file, "r", encoding="utf-8", errors="ignore") as f:
                    head = f.read().strip()
        return head[:7] if len(head) >= 7 else "local"
    except OSError:
        return "local"


def _sha256_16(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def _alive_threads(executor: Optional[concurrent.futures.ThreadPoolExecutor]) -> int:
    if executor is None:
        return 0
    return sum(1 for t in (getattr(executor, "_threads", ()) or ()) if t.is_alive())


class RelateAnythingAdapter(L2RelationModel):
    """本地 RelateAnything 适配器：惰性加载、离线优先、单线程超时执行。"""

    def __init__(self, repo_path: str | os.PathLike, checkpoint: str | os.PathLike,
                 vocabulary: Optional[Sequence[str]] = None,
                 infer_timeout_s: Optional[float] = INFER_TIMEOUT_S_DEFAULT,
                 device: str = "cpu",
                 load_timeout_s: Optional[float] = LOAD_TIMEOUT_S_DEFAULT) -> None:
        self.repo_path = os.fspath(repo_path)
        self.checkpoint = os.fspath(checkpoint)
        self._repo_abs = os.path.abspath(self.repo_path)
        self.vocabulary: Tuple[str, ...] = tuple(vocabulary) if vocabulary else ()
        self.infer_timeout_s = (float(infer_timeout_s)
                                if infer_timeout_s is not None and infer_timeout_s > 0
                                else None)
        self._load_timeout_s = (float(load_timeout_s)
                                if load_timeout_s is not None and load_timeout_s > 0
                                else None)
        self.device = device
        self._commit_code = _git_short_code(self._repo_abs)
        self.model_ref = f"relateanything/{self._commit_code}/{os.path.basename(self.checkpoint)}"

        self._lock = threading.Lock()
        self._executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
        self._model: Any = None
        self._active_vocab: Optional[Tuple[str, ...]] = None
        self._phase = "unloaded"
        self._load_error: Optional[str] = None
        self._closed = False
        self._pending: List[concurrent.futures.Future] = []

    def infer(self, frame_bgr, boxes_px, labels, vocabulary) -> List[dict]:
        if self._closed:
            raise AdapterIsolated("backend_isolated: adapter is closed", code="backend_isolated")
        if boxes_px is None or len(boxes_px) < 2:
            return []
        model = self._ensure_loaded()
        executor = self._get_executor()
        vocab = tuple(vocabulary) if vocabulary else ()
        try:
            fut = executor.submit(self._predict_once, model, frame_bgr, boxes_px, labels, vocab)
        except RuntimeError:
            raise AdapterIsolated("backend_isolated: executor is shut down", code="backend_isolated") from None
        with self._lock:
            self._pending = [f for f in self._pending if not f.done()] + [fut]
        try:
            return fut.result(timeout=self.infer_timeout_s)
        except TimeoutError:
            if fut.done():
                cause = fut.exception()
                raise InferFailed(f"infer_failed: upstream TimeoutError: {cause!r}") from cause
            raise InferTimeout(f"timeout: RelateAnything infer exceeded {self.infer_timeout_s}s") from None
        except Exception as exc:
            if getattr(exc, "code", None) in _BACKEND_CODES:
                raise
            raise InferFailed(f"infer_failed: {type(exc).__name__}: {exc}") from exc

    def close(self, timeout_s: float = 5.0) -> Dict[str, Any]:
        with self._lock:
            self._closed = True
            self._phase = "isolated"
            pending = [f for f in self._pending if not f.done()]
            executor = self._executor
        deadline = time.monotonic() + max(float(timeout_s), 0.0)
        for fut in pending:
            rem = max(deadline - time.monotonic(), 0.0)
            try:
                fut.result(timeout=rem)
            except (Exception, concurrent.futures.CancelledError):
                pass
        still = [f for f in pending if not f.done()]
        if executor is not None:
            try:
                executor.shutdown(wait=not still)
            except Exception:
                pass
        self._model = None
        return {
            "closed": not still,
            "pending_calls": len(still),
            "threads_alive": _alive_threads(executor),
            "close_incomplete": bool(still),
        }

    def diagnostic(self) -> Dict[str, Any]:
        with self._lock:
            pending = [f for f in self._pending if not f.done()]
            return {
                "phase": self._phase,
                "load_stage": "done" if self._model is not None else None,
                "pending_calls": len(pending),
                "executor_threads_alive": _alive_threads(self._executor),
                "close_incomplete": bool(self._closed and pending),
                "load_error": self._load_error,
            }

    def snapshot(self) -> Dict[str, Any]:
        diag = self.diagnostic()
        return {
            "model_ref": self.model_ref,
            "loaded": self._model is not None,
            "infer_timeout_s": self.infer_timeout_s,
            "load_timeout_s": self._load_timeout_s,
            "closed": self._closed,
            **diag,
        }

    # -- 内部 -----------------------------------------------------------------

    def _get_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        with self._lock:
            if self._closed:
                raise AdapterIsolated("backend_isolated: adapter is closed", code="backend_isolated")
            if self._executor is None:
                self._executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="scam-l2-relateanything")
            return self._executor

    def _check_missing(self) -> List[str]:
        missing: List[str] = []
        if not os.path.isdir(self._repo_abs):
            missing.append(f"repo directory not found: {self.repo_path}")
        elif not os.path.isfile(os.path.join(self._repo_abs, "relsgg", "__init__.py")):
            missing.append(f"relsgg package not found under repo_path: {self.repo_path}")
        if not os.path.isfile(self.checkpoint):
            missing.append(f"checkpoint file not found: {self.checkpoint}")
        else:
            ckpt_dir = os.path.dirname(os.path.abspath(self.checkpoint))
            text_student = os.path.join(ckpt_dir, "text_student.pt")
            if not os.path.isfile(text_student):
                missing.append(f"text_student.pt not found beside checkpoint: {text_student}")
            elif not any(
                all(os.path.isfile(os.path.join(ckpt_dir, f)) for f in layout)
                for layout in (("tokenizer.json",), ("vocab.json", "merges.txt"))
            ):
                missing.append(f"tokenizer files not found beside checkpoint: {ckpt_dir}")
        return missing

    def _ensure_loaded(self):
        if self._model is not None:
            return self._model
        missing = self._check_missing()
        if missing:
            raise ModelUnavailable(
                "model_unavailable: RelateAnything missing: " + "; ".join(missing),
                code="model_unavailable", missing=missing)
        executor = self._get_executor()
        with self._lock:
            if self._model is not None:
                return self._model
            self._phase = "loading"
        fut = executor.submit(self._load_worker)
        try:
            return fut.result(timeout=self._load_timeout_s)
        except TimeoutError:
            with self._lock:
                self._phase = "unloaded"
                self._load_error = f"LoadTimeout: exceeded {self._load_timeout_s}s"
            raise ModelUnavailable(
                f"load_timeout: RelateAnything load exceeded {self._load_timeout_s}s",
                code="load_timeout") from None
        except Exception as exc:
            with self._lock:
                self._phase = "unloaded"
                self._load_error = f"{type(exc).__name__}: load failed"
            if getattr(exc, "code", None) in _BACKEND_CODES:
                raise
            raise ModelUnavailable(
                f"model_unavailable: RelateAnything load failed: {type(exc).__name__}: {exc}",
                code="model_unavailable",
                missing=[f"{type(exc).__name__}: {exc}"]) from exc

    def _load_worker(self):
        if self._repo_abs not in sys.path:
            sys.path.insert(0, self._repo_abs)
        importlib.import_module("torch")
        relsgg = importlib.import_module("relsgg")
        ckpt_dir = os.path.dirname(os.path.abspath(self.checkpoint))
        text_student = os.path.join(ckpt_dir, "text_student.pt")
        predicates = list(self.vocabulary) if self.vocabulary else None
        ra = relsgg.RelateAnything.from_checkpoint(
            self.checkpoint, predicates=predicates, device=self.device,
            text_student=text_student)
        sha16 = _sha256_16(self.checkpoint)
        with self._lock:
            self._model = ra
            self._active_vocab = (tuple(self.vocabulary) if self.vocabulary
                                  else tuple(ra.predicates))
            if sha16:
                self.model_ref = f"relateanything/{self._commit_code}/{sha16}"
            self._phase = "ready"
            self._load_error = None
        return ra

    def _predict_once(self, model, frame_bgr, boxes_px, labels, vocabulary) -> List[dict]:
        if vocabulary and vocabulary != self._active_vocab:
            try:
                model.set_vocabulary(list(vocabulary))
            except Exception as exc:
                raise ModelUnavailable(
                    f"model_unavailable: set_vocabulary failed: {type(exc).__name__}: {exc}",
                    code="model_unavailable") from exc
            self._active_vocab = tuple(vocabulary)
        boxes = np.asarray(boxes_px, dtype=np.float32).reshape(-1, 4)
        decomposed = model.predict(
            frame_bgr, boxes,
            box_labels=([str(x) for x in labels] if labels is not None else None),
            decompose=True)
        out: List[dict] = []
        for graph_tag in ("spatial", "semantic"):
            for t in (decomposed or {}).get(graph_tag, ()) or ():
                out.append({
                    "s": int(t.subject_idx),
                    "o": int(t.object_idx),
                    "relation": str(t.predicate),
                    "graph": graph_tag,
                    "score": float(t.score),
                })
        return out
