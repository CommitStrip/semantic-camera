"""模型管理面板与后台任务：清单真实性、并发保护、接口契约。"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from scam import model_jobs, model_panel, model_registry

#: 默认检测模型（RTMDet-n）：.gitignore 忽略 *.onnx，全新 clone 里没有这个文件。
#: 相关断言在文件缺失时跳过（资源不在本机），而不是假装已安装。
DEFAULT_DETECTOR = "rtmdet-n-person"
_SKIP_NO_DETECTOR = (
    "检测模型不随仓库分发（*.onnx 不入库），"
    "用 scripts/model.py pull rtmdet-n-person 获取后再跑")


def _require_detector():
    if not model_registry.is_installed(DEFAULT_DETECTOR):
        pytest.skip(_SKIP_NO_DETECTOR)


VENUE = {
    "version": "0.3",
    "cameras": [{"id": "cam1", "enabled": True, "source": "0",
                 "source_kind": "camera", "detector": {"engine": "none"}}],
    "l3": {"enabled": True, "provider": "local"},
}


@pytest.fixture(autouse=True)
def _clean_jobs():
    model_jobs.reset()
    yield
    model_jobs.reset()


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.delenv("SEMANTIC_CAMERA_MODELS", raising=False)
    return tmp_path


# -- 清单 -------------------------------------------------------------
def test_catalog_view_reports_real_install_state(isolated):
    view = model_panel.catalog_view(VENUE)
    assert view["schema"] == "scam.models/v1"
    by_name = {item["name"]: item for item in view["models"]}
    assert by_name["internvl-1b"]["installed"] is False
    assert by_name["internvl-1b"]["size_mb"] == 0, "未安装不能报体积"
    assert DEFAULT_DETECTOR in by_name, "默认检测器必须出现在清单里"


def test_catalog_view_reports_detector_install_state_honestly(isolated):
    """检测模型装没装必须如实显示，不猜测、不冒充。"""
    view = model_panel.catalog_view(VENUE)
    by_name = {item["name"]: item for item in view["models"]}
    expected = model_registry.is_installed(DEFAULT_DETECTOR)
    assert by_name[DEFAULT_DETECTOR]["installed"] is expected


def test_catalog_view_marks_selected_model(isolated, tmp_path, monkeypatch):
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path / "models"))
    target = model_registry.install_dir("internvl-1b")
    target.mkdir(parents=True)
    (target / "config.json").write_text("{}", encoding="utf-8")
    venue = {"l3": {"enabled": True, "provider": "local",
                    "model_path": str(target)}}
    view = model_panel.catalog_view(venue)
    assert view["selected"] == "internvl-1b"
    selected = [item for item in view["models"] if item["selected"]]
    assert len(selected) == 1


def test_catalog_view_selected_is_none_for_unknown_path(isolated):
    venue = {"l3": {"model_path": "C:/somewhere/else"}}
    view = model_panel.catalog_view(venue)
    assert view["selected"] is None
    assert view["config_problem"] is None, "认不出的路径不算配置错误，只是未选用"


def test_catalog_view_reports_non_vlm_model_path_as_problem(isolated):
    """把检测模型写进 model_path 是配置错误：值守会起不来，面板必须说出来。"""
    target = str(model_registry.install_dir(DEFAULT_DETECTOR))
    view = model_panel.catalog_view({"l3": {"model_path": target}})
    assert view["selected"] is None, "检测模型不能显示成当前在用"
    assert view["config_problem"], "必须明确报出配置错误"
    assert DEFAULT_DETECTOR in view["config_problem"]


def test_catalog_view_reports_missing_requirements(isolated):
    view = model_panel.catalog_view(VENUE)
    for item in view["models"]:
        assert isinstance(item["missing_requirements"], list)


def test_catalog_view_lists_current_cloud_model(isolated):
    """当前用云端理解时，模型表必须有一行云端模型，不能只列本机模型。"""
    venue = {"l3": {"enabled": True, "provider": "cloud",
                    "model": "deepseek-vl", "base_url": "https://api.example/v1",
                    "key_env": "K", "image_upload_consent": True}}
    view = model_panel.catalog_view(venue)
    by_name = {item["name"]: item for item in view["models"]}
    cloud = by_name["deepseek-vl"]
    assert cloud["location"] == "cloud"
    assert cloud["purpose"] == "vlm"
    assert cloud["installed"] is True
    assert view["selected"] == "deepseek-vl"


# -- 后台任务 ---------------------------------------------------------
def test_job_records_real_steps():
    started = threading.Event()

    def work(log):
        log("第一步")
        started.set()
        return {"ok": True}

    job = model_jobs.start("pull", "demo", work)
    # 任务可能在 start() 返回前就跑完（线程立即执行）；只断言它能被观察到。
    assert job["state"] in ("running", "done")
    assert started.wait(2.0)
    for _ in range(60):
        snapshot = model_jobs.snapshot(job["id"])
        if snapshot["state"] != "running":
            break
        time.sleep(0.05)
    assert snapshot["state"] == "done"
    assert snapshot["result"] == {"ok": True}
    assert [entry["text"] for entry in snapshot["log"]] == ["第一步"]


def test_job_failure_is_recorded_not_hidden():
    def work(_log):
        raise RuntimeError("磁盘满了")

    job = model_jobs.start("pull", "demo", work)
    for _ in range(60):
        snapshot = model_jobs.snapshot(job["id"])
        if snapshot["state"] != "running":
            break
        time.sleep(0.05)
    assert snapshot["state"] == "failed"
    assert "磁盘满了" in snapshot["error"]


def test_same_model_cannot_run_two_jobs_at_once():
    gate = threading.Event()

    def work(_log):
        gate.wait(2.0)
        return {}

    model_jobs.start("pull", "demo", work)
    with pytest.raises(model_jobs.JobBusy):
        model_jobs.start("pull", "demo", work)
    gate.set()


def test_different_kinds_on_same_model_are_independent():
    gate = threading.Event()

    def work(_log):
        gate.wait(2.0)
        return {}

    model_jobs.start("pull", "demo", work)
    second = model_jobs.start("verify", "demo", work)
    assert second["state"] == "running"
    gate.set()


def test_latest_returns_most_recent_for_name():
    model_jobs.start("pull", "a", lambda log: {})
    model_jobs.start("pull", "b", lambda log: {})
    time.sleep(0.05)
    assert model_jobs.latest("a")["name"] == "a"
    assert model_jobs.latest() is not None


def test_snapshot_unknown_returns_none():
    assert model_jobs.snapshot("nope") is None


def test_log_is_bounded():
    def work(log):
        for index in range(200):
            log("第 %d 步" % (index,))
        return {}

    job = model_jobs.start("pull", "demo", work)
    for _ in range(80):
        snapshot = model_jobs.snapshot(job["id"])
        if snapshot["state"] != "running":
            break
        time.sleep(0.05)
    assert len(snapshot["log"]) <= 50, "日志不能无限增长"


# -- 面板动作 ---------------------------------------------------------
def test_pull_rejects_unknown_model_without_creating_job(isolated):
    with pytest.raises(model_registry.UnknownModel):
        model_panel.pull("no-such-model")
    assert model_jobs.running() == []


def test_verify_requires_installed_model(isolated):
    with pytest.raises(ValueError):
        model_panel.verify("internvl-1b")
    assert model_jobs.running() == []


def test_verify_rejects_non_vlm_kind(isolated):
    """检测模型不能拿看图说话的探针去验：只会得到一句莫名其妙的加载失败。"""
    with pytest.raises(ValueError) as captured:
        model_panel.verify(DEFAULT_DETECTOR)
    assert "只能验证理解模型" in str(captured.value)
    assert model_jobs.running() == []


def test_pull_of_installed_model_is_a_no_op(isolated):
    """已安装的模型再 pull 只回报 already，不重新下载。"""
    _require_detector()
    job = model_panel.pull(DEFAULT_DETECTOR)
    for _ in range(60):
        snapshot = model_jobs.snapshot(job["id"])
        if snapshot["state"] != "running":
            break
        time.sleep(0.05)
    assert snapshot["state"] == "done"
    assert snapshot["result"]["skipped"] == "already"


# -- 接口 -------------------------------------------------------------
def _serve(tmp_path):
    from scam.server import WorkbenchServer, WorkbenchState
    cfg = tmp_path / "venue.json"
    cfg.write_text(json.dumps(VENUE, ensure_ascii=False), encoding="utf-8")
    state = WorkbenchState(str(tmp_path / "scam.db"), config_path=str(cfg))
    server = WorkbenchServer(state, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, cfg, "http://%s:%d" % server.server_address[:2]


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as response:
        return response.status, json.loads(response.read().decode("utf-8"))


def _post(url, payload):
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def test_api_lists_models(isolated, tmp_path):
    server, _cfg, base = _serve(tmp_path)
    try:
        status, body = _get(base + "/api/models")
        assert status == 200
        assert body["schema"] == "scam.models/v1"
        assert {item["name"] for item in body["models"]} >= {"internvl-1b"}
    finally:
        server.shutdown()


def test_api_pull_rejects_unknown_model(isolated, tmp_path):
    server, _cfg, base = _serve(tmp_path)
    try:
        status, body = _post(base + "/api/models/pull", {"name": "nope"})
        assert status == 400
        assert body["ok"] is False
    finally:
        server.shutdown()


def test_api_pull_requires_name(isolated, tmp_path):
    server, _cfg, base = _serve(tmp_path)
    try:
        status, body = _post(base + "/api/models/pull", {})
        assert status == 400
        assert "缺少模型名" in body["reason"]
    finally:
        server.shutdown()


def test_api_verify_refuses_uninstalled(isolated, tmp_path):
    server, _cfg, base = _serve(tmp_path)
    try:
        status, body = _post(base + "/api/models/verify",
                             {"name": "internvl-1b"})
        assert status == 400
        assert "尚未安装" in body["reason"]
    finally:
        server.shutdown()


def _install_fake_vlm(tmp_path, monkeypatch):
    monkeypatch.setenv("SEMANTIC_CAMERA_MODELS", str(tmp_path / "models"))
    target = model_registry.install_dir("internvl-1b")
    target.mkdir(parents=True, exist_ok=True)
    (target / "config.json").write_text("{}", encoding="utf-8")
    return target


def test_api_select_writes_config(isolated, tmp_path, monkeypatch):
    target = _install_fake_vlm(tmp_path, monkeypatch)
    server, cfg, base = _serve(tmp_path)
    try:
        status, body = _post(base + "/api/models/select",
                             {"name": "internvl-1b"})
        assert status == 200
        assert body["ok"] is True
        assert body["restart_required"] is True
        saved = json.loads(cfg.read_text(encoding="utf-8"))
        assert saved["l3"]["provider"] == "local"
        assert saved["l3"]["enabled"] is True
        assert saved["l3"]["model_path"] == str(target)
    finally:
        server.shutdown()


def test_api_select_refuses_non_vlm_kind(isolated, tmp_path):
    """检测模型写进理解配置会让值守起不来，界面看着却像成功——必须后端拒绝。"""
    server, cfg, base = _serve(tmp_path)
    try:
        status, body = _post(base + "/api/models/select",
                             {"name": DEFAULT_DETECTOR})
        assert status == 400
        assert "只有理解模型" in body["reason"]
        saved = json.loads(cfg.read_text(encoding="utf-8"))
        assert "model_path" not in saved["l3"], "被拒绝的请求不能改动配置"
    finally:
        server.shutdown()


def test_api_select_refuses_uninstalled(isolated, tmp_path):
    server, _cfg, base = _serve(tmp_path)
    try:
        status, body = _post(base + "/api/models/select",
                             {"name": "internvl-1b"})
        assert status == 400
        assert "尚未安装" in body["reason"]
    finally:
        server.shutdown()


def test_api_job_status_unknown_is_404(isolated, tmp_path):
    server, _cfg, base = _serve(tmp_path)
    try:
        with pytest.raises(urllib.error.HTTPError) as captured:
            _get(base + "/api/models/job?id=nope")
        assert captured.value.code == 404
    finally:
        server.shutdown()


def test_api_job_requires_id(isolated, tmp_path):
    server, _cfg, base = _serve(tmp_path)
    try:
        with pytest.raises(urllib.error.HTTPError) as captured:
            _get(base + "/api/models/job")
        assert captured.value.code == 400
    finally:
        server.shutdown()


def test_advanced_page_exposes_model_section(isolated):
    """旧页面模型管理器退场，等价约束落在高级页「模型」分区。

    分区消费 ``/api/models`` 的清单（含 installed 等真实状态），
    「在设置中更换」跳到设置的理解分区，不在高级页直接改配置。
    """
    from tests.ui_assets import copy_flat, read_ui_js

    page = read_ui_js("pages/advanced.js")
    api = read_ui_js("api.js")
    copy = copy_flat()
    assert "['models', 'navModels', 'cpu']" in page
    # 拉取入口收敛到 modelsSection.reload()：采用/取消登记/重试都走它，
    # 保证"先请求再画表"，不会拿空 payload 把表刷白。
    assert "modelsSection.reload = () => api.models()" in page
    assert "models: () => request('/api/models')" in api
    assert "ctxRef.navigate('#/settings/understanding')" in page
    assert "t('advanced.modelsTitle')" in page
    assert "t('advanced.modelsChange')" in page
    assert "model.installed" in page
    assert copy["advanced.modelsChange"] == "在设置中更换"
    assert copy["advanced.modelsEmpty"] == "还没有读到模型信息"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
