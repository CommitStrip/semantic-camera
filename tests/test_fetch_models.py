"""LZ-055 模型交付脚本测试：白名单边界/哈希校验/原子入位/围栏（不真下载）。"""

import os
import urllib.request
from pathlib import Path

import pytest

import scripts.fetch_models as fm


# ---------- URL 白名单边界 ----------

def test_url_must_be_in_frozen_registry(monkeypatch):
    with pytest.raises(ValueError, match="白名单"):
        fm._assert_safe_url("https://github.com/evil/other.onnx")


def test_http_rejected_even_if_whitelisted_host(monkeypatch):
    url = "http://github.com/RangiLyu/nanodet/releases/download/x/y.onnx"
    monkeypatch.setitem(fm.MODELS, "probe",
                        {"url": url, "sha256": None, "path": "models/p.onnx"})
    with pytest.raises(ValueError, match="HTTPS"):
        fm._assert_safe_url(url)


def test_non_public_ip_rejected(monkeypatch):
    url = "https://github.com/x/y.onnx"
    monkeypatch.setitem(fm.MODELS, "probe",
                        {"url": url, "sha256": None, "path": "models/p.onnx"})

    def fake_resolve(host, port):
        return [(2, 0, 0, "", ("192.168.1.5", port))]
    monkeypatch.setattr(fm.socket, "getaddrinfo", fake_resolve)
    with pytest.raises(ValueError, match="非公网"):
        fm._assert_safe_url(url)


def test_redirect_to_non_whitelisted_host_refused():
    """重定向逐跳限白名单：跳出白名单立即拒绝（不跳第三方）。"""
    handler = fm._WhitelistRedirect()
    with pytest.raises(Exception, match="拒绝重定向"):
        handler.redirect_request(None, None, 302, "Found", {},
                                 "https://evil.example/x")
    with pytest.raises(Exception, match="拒绝重定向"):
        handler.redirect_request(None, None, 302, "Found", {},
                                 "http://github.com/x")


def test_redirect_to_whitelisted_cdn_allowed():
    """GitHub Release 资产会 302 到白名单资产域：必须允许，否则官方源永远下不来。"""
    handler = fm._WhitelistRedirect()
    req = urllib.request.Request("https://github.com/a/b.onnx")
    followed = handler.redirect_request(
        req, None, 302, "Found", {},
        "https://objects.githubusercontent.com/a/b.onnx")
    assert followed is not None and followed.full_url.endswith("b.onnx")


# ---------- fetch：未冻结拒绝下载 / 哈希不符不落位 / 成功原子入位 ----------

def test_registry_default_model_url_and_hash_are_frozen():
    """交付清单必须是成对冻结的公网 HTTPS 资产（占位 None 视为未冻结）。"""
    item = fm.MODELS["rtmdet-n-person"]
    assert item["url"].startswith("https://huggingface.co/")
    assert item["url"].endswith(".onnx")
    assert isinstance(item["sha256"], str) and len(item["sha256"]) == 64, \
        "哈希未冻结会静默关闭自动下载，必须显式冻结"
    host = fm.urllib.request.urlparse(item["url"]).hostname
    assert fm._host_allowed(host), "下载源域名必须在白名单内"


def test_registry_has_no_nanodet_entry():
    """NanoDet 已从产品移除：清单里不得再出现它的下载项。"""
    assert "nanodet" not in fm.MODELS
    assert not any("nanodet" in item["url"].lower()
                   for item in fm.MODELS.values())


def test_cdn_hosts_allowed_by_suffix_not_enumeration():
    """HF 的 CDN 主机名带地域前缀且会变，逐个枚举必然漏。

    围栏不是 CDN 主机名，而是下载物的冻结 SHA-256。
    """
    assert fm._host_allowed("huggingface.co")
    assert fm._host_allowed("cdn-lfs-us-1.hf.co")
    assert fm._host_allowed("us.aws.cdn.hf.co")
    assert fm._host_allowed("cas-bridge.xethub.hf.co")
    assert not fm._host_allowed("evil.example")
    assert not fm._host_allowed("huggingface.co.evil.example")
    assert not fm._host_allowed("")


def test_fetch_refuses_unfrozen_sha(tmp_path, monkeypatch):
    called = []
    monkeypatch.setitem(fm.MODELS, "probe",
                        {"url": "https://github.com/a/b.onnx",
                         "sha256": None, "path": "models/probe.onnx"})
    monkeypatch.setattr(fm, "_download_to",
                        lambda *a, **k: called.append(1) or str(tmp_path))
    state, _ = fm.fetch("probe")
    assert state == "unfrozen" and not called


def test_fetch_mismatch_discards(tmp_path, monkeypatch):
    monkeypatch.setitem(fm.MODELS, "probe",
                        {"url": "https://github.com/a/b.onnx",
                         "sha256": "0" * 64, "path": "models/probe.onnx"})
    bad = tmp_path / "models" / "probe.onnx.download"
    bad.parent.mkdir(parents=True)
    bad.write_bytes(b"wrong-content")
    monkeypatch.setattr(fm, "_download_to", lambda *a, **k: str(bad))
    monkeypatch.setattr(fm, "_repo_root", lambda: str(tmp_path))

    state, detail = fm.fetch("probe")

    assert state == "mismatch"
    assert not bad.exists(), "哈希不符的下载物必须被删除"
    assert not (tmp_path / "models" / "probe.onnx").exists()


def test_fetch_success_atomic(tmp_path, monkeypatch):
    import hashlib
    content = b"model-bytes"
    digest = hashlib.sha256(content).hexdigest()
    monkeypatch.setitem(fm.MODELS, "probe",
                        {"url": "https://github.com/a/b.onnx",
                         "sha256": digest, "path": "models/probe.onnx"})
    good = tmp_path / "models" / "probe.onnx.download"
    good.parent.mkdir(parents=True)
    good.write_bytes(content)
    monkeypatch.setattr(fm, "_download_to", lambda *a, **k: str(good))
    monkeypatch.setattr(fm, "_repo_root", lambda: str(tmp_path))

    state, detail = fm.fetch("probe")

    assert state == "ok"
    assert (tmp_path / "models" / "probe.onnx").read_bytes() == content
    assert not good.exists(), "临时文件必须被原子改名消费"


def test_download_dir_outside_repo_rejected(tmp_path):
    with pytest.raises(ValueError, match="越出仓库根"):
        fm._download_to("https://github.com/a/b.onnx", str(tmp_path / "elsewhere"))


# ---------- verify_local 围栏 ----------

def test_verify_local_dotdot_rejected():
    state, _ = fm.verify_local("models/../../x.onnx")
    assert state == "invalid_path"


def test_verify_local_outside_repo_rejected(tmp_path):
    state, _ = fm.verify_local(str(tmp_path / "x.onnx"))
    assert state == "invalid_path"


def test_verify_local_roundtrip(tmp_path, monkeypatch):
    import hashlib
    content = b"local-export"
    digest = hashlib.sha256(content).hexdigest()
    target = Path(fm._repo_root()) / "models" / "verify-probe.onnx"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    try:
        state, _ = fm.verify_local(str(target), expect_sha256=digest)
        assert state == "ok"
        state, _ = fm.verify_local(str(target), expect_sha256="0" * 64)
        assert state == "mismatch"
        state, _ = fm.verify_local(str(target))
        assert state == "unfrozen"
    finally:
        target.unlink(missing_ok=True)


# ---------- 状态机与 CLI ----------

def test_status_states(tmp_path, monkeypatch):
    monkeypatch.setattr(fm, "_repo_root", lambda: str(tmp_path))
    rows = {r["model"]: r for r in fm.status()}
    assert rows["rtmdet-n-person"]["state"] == "missing"

    target = tmp_path / "models" / "rtmdet-n-person.onnx"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    rows = {r["model"]: r for r in fm.status()}
    assert rows["rtmdet-n-person"]["state"] == "mismatch", \
        "哈希已冻结后，内容不符的文件只能是 mismatch，不得冒充 ok"


def test_cli_list_exit_zero(monkeypatch):
    monkeypatch.setattr("sys.argv", ["fetch_models.py", "--list"])
    assert fm.main(["--list"]) == 0
