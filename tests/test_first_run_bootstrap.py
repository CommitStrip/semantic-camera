"""首启引导测试（质量门：真实用户路径第一步不得被配置挡死）。

此前：cameras.json 缺失 → 产品入口退出 1（无生成、无指引）；
validate_venue 拒绝空 cameras 数组。修复后：
1. 缺失配置 → bootstrap 生成含一台禁用示例相机的默认档案，validate 通过；
2. cameras: [] 合法（桌面空状态时代）；
3. 损坏 JSON → 入口 exit 1 且信息含配置文件路径与自愈指引。
"""

import http.client
import json
import sqlite3
import threading

import pytest

from scam import nvr_runtime, ui_api
from scam.config import validate_venue
from scam.nvr_runtime import (
    ConvergenceRuntime,
    ConvergenceStartupError,
    bootstrap_default_config,
)
from scam.server import WorkbenchState


def test_bootstrap_generates_valid_venue(tmp_path, capsys):
    config_path = tmp_path / "cameras.json"
    assert not config_path.exists()
    bootstrap_default_config(str(config_path))
    assert config_path.exists()
    venue = json.loads(config_path.read_text(encoding="utf-8"))
    # 生成档案必须通过产品校验（否则首启仍被挡）
    assert validate_venue(venue) == []
    camera = venue["cameras"][0]
    # 示例相机必须禁用（不跑检测循环；产品空态启动）
    assert camera["enabled"] is False
    assert camera["id"] == "example-camera"
    assert venue["l3"]["enabled"] is False  # 出厂 L3 关闭不因首启改变
    out = capsys.readouterr().out
    assert "首次运行" in out and "禁用的示例相机" in out
    assert "重启后生效" in out
    assert "示例相机可在你添加自己的相机后于桌面删除" in out


def test_empty_cameras_list_is_valid_first_run_state():
    """cameras: [] 合法（桌面空状态时代）——不再把首启空配置拒之门外。"""
    assert validate_venue({"cameras": []}) == []


def test_broken_json_still_errors_with_path(tmp_path, capsys, monkeypatch):
    """损坏 JSON 仍 exit 1，但信息含配置文件路径与自愈指引。"""
    broken = tmp_path / "cameras.json"
    broken.write_text("{这不是JSON", encoding="utf-8")
    from scam import nvr_runtime
    rc = nvr_runtime.main(["--config", str(broken),
                           "--db", str(tmp_path / "events.db"),
                           "--seconds", "0.1"])
    assert rc == 1
    out = capsys.readouterr().out
    assert str(broken) in out
    assert "重新生成默认配置" in out


def test_zero_enabled_cameras_starts_empty_workbench(tmp_path, capsys, monkeypatch):
    """零启用相机 + 工作台模式：不退出 1，建空事件库并仅起工作台，跳过 build_runtime。"""
    config_path = tmp_path / "cameras.json"
    db_path = tmp_path / "events.db"
    stop_event = threading.Event()
    observed = {}

    def _forbid_build_runtime(*_args, **_kwargs):
        raise AssertionError("零启用相机空态启动不得调用 build_runtime")

    monkeypatch.setattr(nvr_runtime, "build_runtime", _forbid_build_runtime)

    def _on_lifecycle(event, **fields):
        observed.setdefault("events", []).append(event)
        if event == "http_ready":
            host = fields["host"]
            port = fields["port"]
            conn = http.client.HTTPConnection(host, port, timeout=5.0)
            try:
                conn.request("GET", "/api/ready")
                r_ready = conn.getresponse()
                observed["ready_status"] = r_ready.status
                observed["ready_body"] = json.loads(
                    r_ready.read().decode("utf-8")
                )
                conn.request("GET", "/api/ui/cameras")
                r_cams = conn.getresponse()
                observed["cams_status"] = r_cams.status
                observed["cams_body"] = json.loads(
                    r_cams.read().decode("utf-8")
                )
            finally:
                conn.close()
            stop_event.set()

    rc = nvr_runtime.main(
        ["--config", str(config_path),
         "--db", str(db_path),
         "--host", "127.0.0.1",
         "--port", "0",
         "--no-window"],
        stop_event=stop_event,
        lifecycle_hook=_on_lifecycle,
    )
    assert rc == 0
    assert config_path.is_file()
    assert db_path.is_file()

    # 事件库表结构就绪（events 表存在）
    with sqlite3.connect(str(db_path)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
    assert "events" in tables

    # 真实 HTTP /api/ready 与 ui_api.ready_payload(state) 一致
    assert observed["ready_status"] == 200
    assert observed["ready_body"]["ready"] is True
    assert observed["ready_body"]["database"] is True
    assert observed["ready_body"]["runtime"] is False

    state = WorkbenchState(str(db_path), config_path=str(config_path))
    state.convergence_db = str(db_path)
    state.runtime = None
    direct_ready = ui_api.ready_payload(state)
    assert direct_ready["ready"] is True
    assert direct_ready["database"] is True
    assert direct_ready["runtime"] is False

    # /api/ui/cameras 语义下示例相机存在且为 disabled
    assert observed["cams_status"] == 200
    cams = observed["cams_body"].get("cameras") or []
    assert any(
        c.get("id") == "example-camera"
        and c.get("enabled") is False
        and c.get("state") == "disabled"
        for c in cams
    )

    out = capsys.readouterr().out
    assert ("产品以空状态启动：在桌面设备页添加并启用相机，"
            "添加后会自动在后台接入（热加载）") in out
    assert "示例相机可在你添加自己的相机后于桌面删除" in out


def test_zero_enabled_cameras_no_workbench_exits_with_guidance(tmp_path, capsys):
    """--no-workbench + 零启用相机：维持诚实 exit 1 并输出明确指引。"""
    config_path = tmp_path / "cameras.json"
    db_path = tmp_path / "events.db"
    rc = nvr_runtime.main(
        ["--config", str(config_path),
         "--db", str(db_path),
         "--no-workbench"]
    )
    assert rc == 1
    out = capsys.readouterr().out
    assert "无头模式需要至少一台启用相机" in out
    assert "--no-workbench" in out


def test_convergence_runtime_still_rejects_empty_cameras(tmp_path):
    """ConvergenceRuntime.__init__ 拒绝空相机的合同不破。"""
    with pytest.raises(ConvergenceStartupError):
        ConvergenceRuntime([], event_db=str(tmp_path / "events.db"))
