"""Offline cloud privacy contract tests.

No live HTTP client reaches the network. Cloud-provider privacy contracts are
exercised directly with injected transports.
"""

from __future__ import annotations

import json
import os
import threading
import time
from urllib.error import HTTPError, URLError

import numpy as np
import pytest

from scam import models


def _public_dns(monkeypatch):
    monkeypatch.setattr(
        models, "_resolve_ips", lambda host: {"203.0.113.10"}
    )


def test_post_json_does_not_follow_redirect(monkeypatch):
    captured = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return b'{"ok": true}'

    class Opener:
        def open(self, request, timeout):
            captured["request"] = request
            captured["timeout"] = timeout
            return Response()

    def build(handler):
        captured["handler"] = (
            handler() if isinstance(handler, type) else handler
        )
        return Opener()

    monkeypatch.setattr(models.urllib.request, "build_opener", build)
    assert models._post_json(
        "https://api.example.test", {"x": 1}, 2,
        {"Authorization": "Bearer not-forwarded"},
    ) == {"ok": True}
    handler = captured["handler"]
    assert handler.redirect_request(
        captured["request"], None, 302, "Found", {},
        "https://evil.example.test/collect",
    ) is None


def test_cloud_http_base_rejected_without_dns(monkeypatch):
    _public_dns(monkeypatch)
    with pytest.raises(ValueError, match="https"):
        models.CloudOpenAICompat("http://api.example.test", "m")


def test_current_cloud_missing_key_must_reject(monkeypatch):
    _public_dns(monkeypatch)
    monkeypatch.setenv("C190_KEY", "")
    with pytest.raises(ValueError):
        models.CloudOpenAICompat(
            "https://api.example.test", "m", key_env="C190_KEY"
        )


def test_current_cloud_context_method_must_exist(monkeypatch):
    _public_dns(monkeypatch)
    monkeypatch.setenv("C190_KEY", "test-only")
    provider = models.CloudOpenAICompat(
        "https://api.example.test", "m", key_env="C190_KEY"
    )
    assert callable(getattr(provider, "_context_text", None))


def test_current_cloud_rejects_userinfo_and_query_secret(monkeypatch):
    _public_dns(monkeypatch)
    with pytest.raises(ValueError):
        models.CloudOpenAICompat(
            "https://user:pass@api.example.test/v1?token=SECRET",
            "m",
            key_env="C190_KEY",
        )


def test_current_cloud_transport_error_must_be_visible(monkeypatch):
    _public_dns(monkeypatch)
    monkeypatch.setenv("C190_KEY", "test-only")
    provider = models.CloudOpenAICompat(
        "https://api.example.test", "m", key_env="C190_KEY"
    )
    monkeypatch.setattr(
        models.CloudOpenAICompat,
        "_context_text",
        staticmethod(lambda context: ""),
        raising=False,
    )

    def fail_post(*args, **kwargs):
        raise RuntimeError("HTTP 503 SECRET-DETAIL")

    monkeypatch.setattr(models, "_post_json", fail_post)
    with pytest.raises(Exception, match="503"):
        provider.understand("prompt", ["base64"], {"camera": "c1"})
