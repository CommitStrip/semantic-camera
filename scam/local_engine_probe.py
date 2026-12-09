"""Fast local VLM engine discovery for Ollama and llama.cpp (OpenAI-compatible).

Probes localhost loopback ports concurrently with a short timeout so UI setup
and settings can detect running local vision engines and surface available
models without manual URL typing.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from typing import Any, Callable
import urllib.error
import urllib.request


_VISION_HINTS = (
    "vl",
    "vision",
    "llava",
    "minicpm-v",
    "moondream",
    "qwen2-vl",
    "qwen2.5-vl",
    "qwen3-vl",
    "internvl",
    "pixtral",
    "gemma-3",
    "gemma3",
    "bakllava",
    "cogvlm",
    "phi-3.5-vision",
    "smolvlm",
    "molmo",
)


def is_likely_vision_model(name: str) -> bool:
    """Return True when the model name suggests multimodal/vision support."""
    low = (name or "").strip().lower()
    if not low:
        return False
    return any(hint in low for hint in _VISION_HINTS)


def _default_open(url: str, timeout_s: float) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - loopback constant URLs only
        code = int(getattr(resp, "status", 200) or 200)
        raw = resp.read(2 * 1024 * 1024)
    data = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
    return code, data if isinstance(data, dict) else {}


def _sort_models(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        models,
        key=lambda m: (0 if m.get("vision_likely") else 1, str(m.get("name") or "").lower()),
    )


def _probe_ollama(
    opener: Callable[[str, float], tuple[int, dict[str, Any]]],
    timeout_s: float,
) -> dict[str, Any]:
    base_url = "http://127.0.0.1:11434/v1"
    try:
        code, data = opener("http://127.0.0.1:11434/api/tags", timeout_s)
        if code >= 400:
            return {
                "id": "ollama",
                "channel": "ollama",
                "label": "Ollama",
                "base_url": base_url,
                "available": False,
                "models": [],
                "error": f"http_{code}",
            }
        raw_models = data.get("models") if isinstance(data, dict) else None
        models: list[dict[str, Any]] = []
        if isinstance(raw_models, list):
            for entry in raw_models:
                if isinstance(entry, dict):
                    name = str(entry.get("name") or entry.get("model") or "").strip()
                elif isinstance(entry, str):
                    name = entry.strip()
                else:
                    name = ""
                if not name:
                    continue
                details = entry.get("details") if isinstance(entry, dict) else None
                families = details.get("families") if isinstance(details, dict) else None
                vision = is_likely_vision_model(name) or (
                    isinstance(families, list)
                    and any("clip" in str(f).lower() or "mllama" in str(f).lower() for f in families)
                )
                models.append({"name": name, "vision_likely": bool(vision)})
        return {
            "id": "ollama",
            "channel": "ollama",
            "label": "Ollama",
            "base_url": base_url,
            "available": True,
            "models": _sort_models(models),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "id": "ollama",
            "channel": "ollama",
            "label": "Ollama",
            "base_url": base_url,
            "available": False,
            "models": [],
            "error": type(exc).__name__,
        }


def _probe_llamacpp(
    opener: Callable[[str, float], tuple[int, dict[str, Any]]],
    timeout_s: float,
) -> dict[str, Any]:
    base_url = "http://127.0.0.1:8080/v1"
    try:
        code, data = opener("http://127.0.0.1:8080/v1/models", timeout_s)
        if code >= 400:
            return {
                "id": "llamacpp",
                "channel": "local-api",
                "label": "llama.cpp (llama-server)",
                "base_url": base_url,
                "available": False,
                "models": [],
                "error": f"http_{code}",
            }
        raw_models = data.get("data") if isinstance(data, dict) else None
        models: list[dict[str, Any]] = []
        if isinstance(raw_models, list):
            for entry in raw_models:
                if isinstance(entry, dict):
                    name = str(entry.get("id") or entry.get("name") or "").strip()
                elif isinstance(entry, str):
                    name = entry.strip()
                else:
                    name = ""
                if not name:
                    continue
                models.append({"name": name, "vision_likely": is_likely_vision_model(name)})
        return {
            "id": "llamacpp",
            "channel": "local-api",
            "label": "llama.cpp (llama-server)",
            "base_url": base_url,
            "available": True,
            "models": _sort_models(models),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "id": "llamacpp",
            "channel": "local-api",
            "label": "llama.cpp (llama-server)",
            "base_url": base_url,
            "available": False,
            "models": [],
            "error": type(exc).__name__,
        }


def _probe_vllm(
    opener: Callable[[str, float], tuple[int, dict[str, Any]]],
    timeout_s: float,
) -> dict[str, Any]:
    base_url = "http://127.0.0.1:8000/v1"
    try:
        code, data = opener("http://127.0.0.1:8000/v1/models", timeout_s)
        if code >= 400:
            return {
                "id": "vllm",
                "channel": "local-api",
                "label": "vLLM",
                "base_url": base_url,
                "available": False,
                "models": [],
                "error": f"http_{code}",
            }
        raw_models = data.get("data") if isinstance(data, dict) else None
        models: list[dict[str, Any]] = []
        if isinstance(raw_models, list):
            for entry in raw_models:
                if isinstance(entry, dict):
                    name = str(entry.get("id") or entry.get("name") or "").strip()
                elif isinstance(entry, str):
                    name = entry.strip()
                else:
                    name = ""
                if not name:
                    continue
                vision = is_likely_vision_model(name) or ("svg" in name.lower())
                models.append({"name": name, "vision_likely": bool(vision)})
        return {
            "id": "vllm",
            "channel": "local-api",
            "label": "vLLM",
            "base_url": base_url,
            "available": True,
            "models": _sort_models(models),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "id": "vllm",
            "channel": "local-api",
            "label": "vLLM",
            "base_url": base_url,
            "available": False,
            "models": [],
            "error": type(exc).__name__,
        }


def probe_local_engines(
    *,
    timeout_s: float = 0.6,
    opener: Callable[[str, float], tuple[int, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Probe common local VLM servers (Ollama, llama.cpp, vLLM) in parallel."""
    fn = opener or _default_open
    timeout = max(0.1, min(float(timeout_s), 5.0))
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_ollama = pool.submit(_probe_ollama, fn, timeout)
        f_llama = pool.submit(_probe_llamacpp, fn, timeout)
        f_vllm = pool.submit(_probe_vllm, fn, timeout)
        engines = [f_ollama.result(), f_llama.result(), f_vllm.result()]

    recommended: dict[str, Any] | None = None
    for eng in engines:
        if not eng.get("available"):
            continue
        models = eng.get("models") or []
        best = models[0]["name"] if models else ""
        recommended = {
            "id": eng["id"],
            "channel": eng["channel"],
            "base_url": eng["base_url"],
            "model": best,
        }
        break
    return {
        "engines": engines,
        "any_available": any(bool(e.get("available")) for e in engines),
        "recommended": recommended,
    }
