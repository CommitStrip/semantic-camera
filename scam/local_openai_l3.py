"""Local OpenAI-compatible VLM backend for Ollama and llama.cpp (llama-server).

Enforces loopback/private host validation via ``validate_base(..., allow_local=True,
allow_public=False)`` so camera frames never leave the LAN/host. Implements the
same ``understand_frames`` / ``warmup`` / ``close`` / ``last_usage`` interface as
``CloudVisionBackend`` so ``ConvergenceRuntime`` uses it transparently.
"""
from __future__ import annotations

import base64
import json
from typing import Any, Callable
import urllib.error
import urllib.request

from scam.models import CloudOpenAICompat, validate_base


_JPEG_QUALITY = 85
_MAX_FRAMES = 4


def _normalize_v1_base(base_url: str) -> str:
    clean = str(base_url or "").strip().rstrip("/")
    if not clean:
        raise ValueError("base_url 不能为空")
    validate_base(clean, allow_local=True, allow_public=False)
    if clean.endswith("/v1"):
        return clean
    return f"{clean}/v1"


def _default_open_json(
    url: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout_s: float = 30.0,
) -> tuple[int, dict[str, Any]]:
    data_bytes = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, hdrs, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, data=data_bytes, method=method, headers=headers)
    try:
        with opener.open(req, timeout=timeout_s) as resp:  # noqa: S310 - validated local base URL
            code = int(getattr(resp, "status", 200) or 200)
            raw = resp.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        code = int(getattr(exc, "code", 500) or 500)
        return code, {}
    parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
    return code, parsed if isinstance(parsed, dict) else {}


class LocalOpenAIVisionBackend:
    """Fast local OpenAI-compatible VLM adapter (Ollama / llama-server)."""

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        max_frames: int = _MAX_FRAMES,
        timeout_s: float = 60.0,
        max_tokens: int = 512,
        requester: Callable[..., tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        clean_model = str(model or "").strip()
        if not clean_model:
            raise ValueError("本地推理模型名称不能为空")
        self.v1_base = _normalize_v1_base(base_url)
        self.model = clean_model
        self.max_frames = max(1, int(max_frames))
        self.timeout_s = max(1.0, float(timeout_s))
        self.max_tokens = max(64, int(max_tokens))
        self.model_ref = f"local-api:{clean_model}"
        self._requester = requester or _default_open_json
        self.last_error: str | None = None
        self._last_usage: dict[str, Any] | None = None

    def last_usage(self) -> dict[str, Any]:
        if isinstance(self._last_usage, dict):
            return dict(self._last_usage)
        return {
            "input_tokens": None,
            "output_tokens": None,
            "cache_hit_tokens": None,
            "cache_miss_tokens": None,
            "reasoning_tokens": None,
            "source": "unavailable",
        }

    @staticmethod
    def _encode(frames) -> list[str]:
        try:
            import cv2
        except Exception:  # noqa: BLE001
            return []
        out: list[str] = []
        for frame in frames:
            try:
                ok, buffer = cv2.imencode(
                    ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, _JPEG_QUALITY]
                )
            except Exception:  # noqa: BLE001
                return []
            if not ok:
                return []
            out.append(base64.b64encode(buffer.tobytes()).decode("ascii"))
        return out

    def understand_frames(self, prompt: str, frames_bgr, frames_meta=None) -> dict[str, Any]:
        frames = [f for f in (frames_bgr or []) if f is not None]
        if not frames:
            self.last_error = "no_frames"
            return {"error": "no_frames"}
        frames = frames[-self.max_frames :]
        encoded = self._encode(frames)
        if not encoded:
            self.last_error = "frame_encode_failed"
            return {"error": "frame_encode_failed"}

        content: list[dict[str, Any]] = [{"type": "text", "text": str(prompt or "").strip()}]
        for b64 in encoded:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                }
            )
        body = {
            "model": self.model,
            "stream": False,
            "temperature": 0,
            "max_tokens": self.max_tokens,
            "messages": [{"role": "user", "content": content}],
        }
        try:
            code, resp = self._requester(
                f"{self.v1_base}/chat/completions",
                method="POST",
                body=body,
                timeout_s=self.timeout_s,
            )
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc) or type(exc).__name__
            return {"error": self.last_error}

        if code >= 400:
            self.last_error = f"local_api_http_{code}"
            return {"error": self.last_error}

        usage = CloudOpenAICompat._usage_from_response(resp)
        self._last_usage = usage

        choices = resp.get("choices") if isinstance(resp, dict) else None
        text = ""
        if isinstance(choices, list) and choices:
            first = choices[0] if isinstance(choices[0], dict) else {}
            msg = first.get("message") if isinstance(first.get("message"), dict) else {}
            raw_content = msg.get("content")
            if isinstance(raw_content, str):
                text = raw_content
            elif isinstance(raw_content, list):
                text = "".join(
                    str(part.get("text") or "")
                    for part in raw_content
                    if isinstance(part, dict)
                )
        text = text.strip()
        if not text:
            self.last_error = "empty_text"
            return {"error": "empty_text", "usage": usage}

        self.last_error = None
        return {"text": text, "usage": usage}

    def judge_text(self, prompt: str) -> str | None:
        """纯文本极速复核（不传图）：给事件连续性判断用；失败返回 None。"""
        body = {
            "model": self.model,
            "stream": False,
            "temperature": 0,
            "max_tokens": 96,
            "messages": [{"role": "user", "content": str(prompt or "").strip()}],
        }
        try:
            code, resp = self._requester(
                f"{self.v1_base}/chat/completions",
                method="POST",
                body=body,
                timeout_s=min(self.timeout_s, 30.0),
            )
        except Exception:  # noqa: BLE001
            return None
        if code >= 400 or not isinstance(resp, dict):
            return None
        choices = resp.get("choices")
        if not isinstance(choices, list) or not choices:
            return None
        first = choices[0] if isinstance(choices[0], dict) else {}
        msg = first.get("message") if isinstance(first.get("message"), dict) else {}
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
        text = str(content or "").strip()
        return text or None

    def warmup(self, *, timeout_s: float | None = None) -> dict[str, Any]:
        """Fast non-blocking availability probe via GET /v1/models."""
        t = 1.5 if timeout_s is None else max(0.2, min(float(timeout_s), 5.0))
        try:
            code, _ = self._requester(
                f"{self.v1_base}/models", method="GET", body=None, timeout_s=t
            )
            if code < 400:
                return {"ok": True, "error": None}
            return {"ok": False, "error": f"local_api_http_{code}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": type(exc).__name__}

    def close(self, *args, **kwargs):
        return []
