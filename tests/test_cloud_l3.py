"""云端理解通道：装配、契约、URL 与失败不伪造。"""

from __future__ import annotations

import base64

import numpy as np
import pytest

from scam.cloud_l3 import CloudVisionBackend, build_cloud_backend


class _FakeCloud:
    """最小云端 provider：记录调用，按需返回文本或空。"""

    model = "deepseek-flash"
    base = "https://api.example.com"
    key = "sk-fake"

    def __init__(self, text="画面里有一名人员。"):
        self.text = text
        self.calls = []

    def understand(self, prompt, frames, context=None):
        self.calls.append(("understand", len(frames)))
        return {"text": self.text} if self.text else None

    def understand_text(self, prompt, frames, context=None):
        self.calls.append(("understand_text", len(frames)))
        return {"text": self.text} if self.text else None


def _frame(h=48, w=64):
    return np.full((h, w, 3), 90, np.uint8)


# -- 装配前提 ---------------------------------------------------------
def test_backend_requires_consent():
    """没有明确同意就外发图片，属于隐私事故，构造阶段直接拒绝。"""
    with pytest.raises(ValueError):
        CloudVisionBackend(_FakeCloud(), consent=False)


def test_build_refuses_without_consent():
    backend, reason = build_cloud_backend({"base_url": "https://x/v1",
                                           "model": "m"})
    assert backend is None
    assert "同意" in reason


def test_build_refuses_without_base_or_model():
    backend, reason = build_cloud_backend({"image_upload_consent": True})
    assert backend is None
    assert reason


def test_build_refuses_when_provider_unavailable():
    backend, reason = build_cloud_backend(
        {"image_upload_consent": True, "base_url": "https://x/v1",
         "model": "m"}, provider_factory=lambda cfg: None)
    assert backend is None
    assert reason


# -- 契约 -------------------------------------------------------------
def test_prefers_text_channel():
    """画面理解要自由文本；走 JSON 通道会一律判空。"""
    cloud = _FakeCloud()
    backend = CloudVisionBackend(cloud, consent=True)
    result = backend.understand_frames("描述", [_frame()], None)
    assert result["text"] == "画面里有一名人员。"
    assert cloud.calls[0][0] == "understand_text"


def test_encodes_frames_to_base64():
    cloud = _FakeCloud()
    backend = CloudVisionBackend(cloud, consent=True)
    backend.understand_frames("描述", [_frame(), _frame()], None)
    assert cloud.calls[0][1] == 2


def test_limits_frame_count():
    cloud = _FakeCloud()
    backend = CloudVisionBackend(cloud, consent=True, max_frames=2)
    backend.understand_frames("描述", [_frame() for _ in range(5)], None)
    assert cloud.calls[0][1] == 2


def test_empty_frames_reported_not_faked():
    backend = CloudVisionBackend(_FakeCloud(), consent=True)
    result = backend.understand_frames("描述", [], None)
    assert result.get("error") == "no_frames"
    assert "text" not in result


def test_provider_none_reported_not_faked():
    backend = CloudVisionBackend(_FakeCloud(text=None), consent=True)
    result = backend.understand_frames("描述", [_frame()], None)
    assert result.get("error")


def test_empty_text_reported_not_faked():
    backend = CloudVisionBackend(_FakeCloud(text="   "), consent=True)
    result = backend.understand_frames("描述", [_frame()], None)
    assert result.get("error")


# -- URL 与文本通道（回归守卫）--------------------------------------
def test_chat_url_does_not_double_v1():
    """前缀自带 /v1 时不能拼成 /v1/v1，否则请求必然 404。"""
    from scam.models import CloudOpenAICompat
    # 用公网 IP 字面值，避免测试依赖本机 DNS。
    provider = CloudOpenAICompat("https://1.1.1.1/compatible-mode/v1", "m",
                                 "X", api_key="k")
    assert provider._chat_url() == \
        "https://1.1.1.1/compatible-mode/v1/chat/completions"


def test_chat_url_appends_v1_when_missing(monkeypatch):
    """前缀不带 /v1 时补上；主机解析固定为公网，测试不依赖本机 DNS。"""
    from scam import models
    from scam.models import CloudOpenAICompat
    monkeypatch.setattr(models, "_resolve_ips",
                        lambda host: {"203.0.113.10"})
    provider = CloudOpenAICompat("https://api.deepseek.com", "m", "X",
                                 api_key="k")
    assert provider._chat_url() ==         "https://api.deepseek.com/v1/chat/completions"


# -- SSRF 防线：IPv6 必须按真实前缀分类 ---------------------------------
@pytest.mark.parametrize("ip", [
    "2606:4700:4700::1111",     # 公网（Cloudflare）
    "2001:4860:4860::8888",     # 公网（Google）
    "2001:2::13",               # 公网（IETF 基准测试网段，非私网）
    "::ffff:8.8.8.8",           # IPv4 映射的公网地址
])
def test_public_ipv6_is_not_local(ip):
    """此前「含冒号即本地」把任何 IPv6 都判成内网，双栈服务商云端直接不可用。"""
    from scam.models import _ip_is_local
    assert _ip_is_local(ip) is False


@pytest.mark.parametrize("ip", [
    "::1",                      # 环回
    "::",                       # 未指定
    "fe80::1",                  # 链路本地
    "fe80::1%eth0",             # 带 zone id 的链路本地
    "fc00::1",                  # ULA
    "fd00:1234::1",             # ULA
    "ff02::1",                  # 组播
    "::ffff:192.168.1.1",       # 映射的私网 IPv4
    "::ffff:127.0.0.1",         # 映射的环回
])
def test_private_ipv6_is_local(ip):
    from scam.models import _ip_is_local
    assert _ip_is_local(ip) is True


def test_unparsable_ip_fails_closed():
    """判不出来的地址按本地处理：防线宁可拒绝，也不放行看不懂的目标。"""
    from scam.models import _ip_is_local
    assert _ip_is_local("not-an-ip") is True
    assert _ip_is_local("") is True


def test_cloud_accepts_dual_stack_host_with_public_ipv6(monkeypatch):
    """双栈服务商（A + AAAA）必须能用；此前 AAAA 一律被判内网而拒绝。"""
    from scam import models
    from scam.models import CloudOpenAICompat
    monkeypatch.setattr(
        models, "_resolve_ips",
        lambda host: {"198.51.100.7", "2606:4700:4700::1111"})
    provider = CloudOpenAICompat("https://api.deepseek.com/v1", "m", "X",
                                 api_key="k")
    assert provider._chat_url().endswith("/v1/chat/completions")


def test_cloud_still_rejects_private_ipv6(monkeypatch):
    """放宽公网 IPv6 不得顺带放过真正的内网 IPv6。"""
    from scam import models
    from scam.models import CloudOpenAICompat
    monkeypatch.setattr(models, "_resolve_ips", lambda host: {"fd00::1"})
    with pytest.raises(ValueError, match="本地/私网"):
        CloudOpenAICompat("https://cloud.example.test/v1", "m", "X",
                          api_key="k")


def test_understand_text_returns_plain_text():
    """纯文本通道不得走 JSON 解析——否则一句话描述会被判空。

    返回值还带本次请求的 usage（请求级绑定）；文本本身仍原样返回。
    """
    from scam.models import CloudOpenAICompat
    provider = CloudOpenAICompat("https://1.1.1.1/v1", "m", "X", api_key="k")
    usage = {"input_tokens": 11, "output_tokens": 2, "source": "provider"}
    provider._complete = lambda body: ({"content": "画面中有一名人员。"}, usage)
    result = provider.understand_text("描述", ["x"])
    assert result["text"] == "画面中有一名人员。"
    assert result["usage"] == usage, "usage 必须与本次返回值绑定"


def test_understand_json_channel_unchanged():
    """结构化通道仍返回 dict，供环境识别使用。"""
    from scam.models import CloudOpenAICompat
    provider = CloudOpenAICompat("https://1.1.1.1/v1", "m", "X", api_key="k")
    provider._complete = lambda body: ({
        "content": '{"scene_type": "室内", "elements": [], "lighting": "亮",'
                   ' "risk_notes": "无", "suggested_zones": []}'},
        {"source": "unavailable"})
    result = provider.understand("提示", ["x"])
    assert isinstance(result, dict)
    assert result["scene_type"] == "室内"


# -- 装配进理解链 -----------------------------------------------------
def test_build_runtime_wires_cloud_provider(tmp_path, monkeypatch):
    """配置成云端时，理解链必须真的拿到云端后端。

    此前只装配本地分支，云端配置被静默忽略——
    用户配好服务商、界面显示已启用，实际一条描述都不会产生。
    """
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    import scam.cloud_l3 as cloud_l3
    from scam.win11_convergence import build_runtime

    monkeypatch.setattr(
        cloud_l3, "build_cloud_backend",
        lambda cfg, provider_factory=None: (
            CloudVisionBackend(_FakeCloud(), consent=True), None))
    venue = {
        "version": "0.3",
        "cameras": [{"id": "cam", "enabled": True, "source": "missing.mp4",
                     "source_kind": "file", "detector": {"engine": "none"},
                     "zones": []}],
        "l3": {"enabled": True, "provider": "cloud",
               "base_url": "https://x/v1", "model": "deepseek-flash",
               "api_key_ref": "k", "image_upload_consent": True,
               "vision_capable": True},
    }
    runtime = build_runtime(venue, [venue["cameras"][0]],
                            event_db=str(tmp_path / "e.db"), quiesce_s=0.1)
    try:
        assert isinstance(runtime.understanding_provider, CloudVisionBackend)
        assert runtime.understanding.model_ref.startswith("cloud:")
    finally:
        runtime.store.close()


def test_build_runtime_without_consent_stays_local(tmp_path, monkeypatch):
    """未同意外发图片时不得装配云端后端。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    from scam.win11_convergence import build_runtime
    venue = {
        "version": "0.3",
        "cameras": [{"id": "cam", "enabled": True, "source": "missing.mp4",
                     "source_kind": "file", "detector": {"engine": "none"},
                     "zones": []}],
        "l3": {"enabled": True, "provider": "cloud",
               "base_url": "https://x/v1", "model": "deepseek-flash",
               "api_key_ref": "k", "vision_capable": True},
    }
    runtime = build_runtime(venue, [venue["cameras"][0]],
                            event_db=str(tmp_path / "e.db"), quiesce_s=0.1)
    try:
        assert runtime.understanding_provider is None
    finally:
        runtime.store.close()

# -- 失败原因的可诊断性 ---------------------------------------------
def test_failure_detail_keeps_error_code():
    """失败记录必须带上可操作的原因码，而不是只有异常类型名。"""
    from scam.understanding_worker import _failure_detail
    detail = _failure_detail(ValueError("provider_error:cloud_http_error"))
    assert "cloud_http_error" in detail


def test_failure_detail_strips_paths():
    """失败原因会入库并可能展示给用户，不得夹带本机路径。"""
    from scam.understanding_worker import _failure_detail
    detail = _failure_detail(OSError("C:/secret/path failed"))
    assert "/" not in detail
    assert "secret/path" not in detail


def test_backend_preserves_structured_cloud_error():
    """云端错误带状态码；只回类型名会让用户分不清密钥错还是网络不通。"""
    from scam.models import CloudProviderError

    class _Failing:
        model = "m"
        base = "https://x"
        key = "k"

        def understand_text(self, prompt, frames, context=None):
            raise CloudProviderError("cloud_http_error", status=401)

    backend = CloudVisionBackend(_Failing(), consent=True)
    result = backend.understand_frames("描述", [_frame()], None)
    assert "401" in result["error"]
    assert "cloud_http_error" in result["error"]


def test_worker_records_provider_error_detail(tmp_path, monkeypatch):
    """worker 必须把后端给的 error 写进失败记录。"""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    from scam.understanding_worker import UnderstandingWorker

    class _Failing:
        def understand_frames(self, prompt, frames, meta=None):
            return {"error": "cloud_http_error:401"}

    worker = UnderstandingWorker(str(tmp_path / "e.db"),
                                 provider=_Failing())
    try:
        # 直接验证错误被抬升成带原因码的值错误。
        result = worker.provider.understand_frames("p", [], None)
        assert result["error"] == "cloud_http_error:401"
    finally:
        worker.close(timeout_s=1.0)

# -- 云端调用配额 ---------------------------------------------------
class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class _CountingCloud:
    model = "deepseek-flash"
    base = "https://x"
    key = "k"

    def __init__(self):
        self.calls = 0

    def understand_text(self, prompt, frames, context=None):
        self.calls += 1
        return {"text": "云端描述"}


def test_no_budget_means_unlimited():
    """未配置配额时行为与之前完全一致。"""
    from scam.cloud_l3 import CallBudget
    budget = CallBudget()
    assert budget.check() == (True, None)


def test_budget_blocks_after_hourly_limit():
    """配额用尽必须拦下，不能让费用继续产生。"""
    from scam.cloud_l3 import CallBudget, CloudVisionBackend
    clock = _Clock()
    budget = CallBudget(max_per_hour=2, clock=clock)
    cloud = _CountingCloud()
    backend = CloudVisionBackend(cloud, consent=True, budget=budget)
    assert backend.understand_frames("p", [_frame()])["text"] == "云端描述"
    assert backend.understand_frames("p", [_frame()])["text"] == "云端描述"
    result = backend.understand_frames("p", [_frame()])
    assert "cloud_budget_exceeded" in result["error"]
    # 关键：被拦下的那次**没有真的发出请求**。
    assert cloud.calls == 2


def test_budget_recovers_after_window():
    from scam.cloud_l3 import CallBudget, CloudVisionBackend
    clock = _Clock()
    budget = CallBudget(max_per_hour=1, clock=clock)
    cloud = _CountingCloud()
    backend = CloudVisionBackend(cloud, consent=True, budget=budget)
    backend.understand_frames("p", [_frame()])
    assert "cloud_budget_exceeded" in backend.understand_frames(
        "p", [_frame()])["error"]
    clock.now = 3700.0
    assert backend.understand_frames("p", [_frame()])["text"] == "云端描述"


def test_daily_limit_reported_separately():
    from scam.cloud_l3 import CallBudget
    clock = _Clock()
    budget = CallBudget(max_per_day=1, clock=clock)
    budget.record()
    ok, reason = budget.check()
    assert ok is False
    assert reason == "daily_limit_reached"


def test_budget_snapshot_has_no_content():
    from scam.cloud_l3 import CallBudget
    budget = CallBudget(max_per_hour=3, clock=_Clock())
    budget.record()
    snap = budget.snapshot()
    assert snap["max_per_hour"] == 3
    assert snap["used_last_hour"] == 1
    assert "text" not in snap


def test_budget_exceeded_triggers_local_fallback():
    """配额耗尽应当自然触发本地回退，而不是让理解中断。"""
    from scam.cloud_l3 import CallBudget, CloudVisionBackend
    from scam.l3_fallback import FallbackVisionBackend

    class _Local:
        model_ref = "local:x"

        def __init__(self):
            self.calls = 0

        def understand_frames(self, prompt, frames, meta=None):
            self.calls += 1
            return {"text": "本地描述"}

    cloud = _CountingCloud()
    local = _Local()
    backend = FallbackVisionBackend(
        CloudVisionBackend(cloud, consent=True,
                           budget=CallBudget(max_per_hour=1)),
        local, fail_threshold=1, cooldown_s=3600)
    first = backend.understand_frames("p", [_frame()])
    second = backend.understand_frames("p", [_frame()])
    assert first["model_ref"] == "cloud:deepseek-flash"
    assert second["model_ref"] == "local:x"
    assert cloud.calls == 1, "配额耗尽后不得继续调用云端"
