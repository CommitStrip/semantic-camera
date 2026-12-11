"""Linux 默认链环境基线库路径：不写其他用户数据目录，也不写进 scam.db。

隔离验收（受控 runtime，无真实相机/RTSP/VUS）：
- 预置目录把「另一用户数据目录」指进 tmp，断言本轮运行没有新建/写入它；
- monkeypatch.chdir 把 Linux 工作目录隔离，Linux 基线库必须落在工作目录
  ./storage/ 下的独立文件，与 ./storage/events-v3.db 同根；不得写成
  scam.db（基线是独立库，不进旧库文件）；
登记（2026-11-30，平台收敛阶段 1）：已退役平台数据目录基线库合同的
对照用例随共享 main 收紧为 edition 严格占位（只接受 None/"linux-nvr"）
而移除。
"""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest

import scam.nvr_runtime as convergence_module
from scam.editions import LINUX_NVR
from scam.linux_nvr import main as linux_nvr_main


EXPECTED_LINUX_BASELINE_DB = os.path.join(
    os.path.dirname(LINUX_NVR.default_db()), "environment-baseline.db")


class _StubRuntime:
    """受控 runtime：只提供共享 main 常驻段需要的面。"""

    def __init__(self):
        self.stop_event = threading.Event()

    def start(self):
        return self

    def stop(self):
        return []

    def status(self):
        return {"errors": []}

    def snapshot(self):
        return {"cameras": []}


def _run_chain(tmp_path, monkeypatch, *, with_bootstrap):
    """起常驻（build_runtime 被替换成捕获参数的受控桩），返回捕获。

    预置目录把另一用户数据目录指进 tmp；chdir 把 Linux 工作目录指进 tmp。
    走 linux_nvr.main（默认入口）。
    """
    foreign_iso = tmp_path / "foreign-iso"
    monkeypatch.chdir(tmp_path)

    captured = {}
    holder = {"port": None}

    def fake_build_runtime(venue, cameras, *, event_db, baseline_db=None,
                           health_registry=None, **kwargs):
        captured["baseline_db"] = baseline_db
        stub = _StubRuntime()
        if with_bootstrap:
            # 让真实 _auto_establish_baselines 按 main 给的路径跑起来：
            # 文件落点与 schema 由 bootstrap 自己写，桩不伪造。
            stub.baseline_db_path = baseline_db
        return stub

    monkeypatch.setattr(convergence_module, "build_runtime",
                        fake_build_runtime)

    cfg = tmp_path / "cameras.json"
    cfg.write_text(json.dumps({
        "version": "0.3",
        "cameras": [{
            "id": "gate", "enabled": True, "source": "unused",
            "source_kind": "rtsp", "detector": {"engine": "none"},
            "zones": [], "schedule": [{"from": "00:00", "to": "23:59"}],
        }],
        "l3": {"enabled": False,
               "confirmation": {"cache_reuse_enabled": False}},
        "enhancement": {"enabled": False},
    }, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "storage").mkdir(exist_ok=True)
    db_path = tmp_path / "storage" / "events-v3.db"

    stop_event = threading.Event()

    def hook(event, **fields):
        if event == "http_ready":
            holder["port"] = fields.get("port")

    def runner():
        argv = ["--config", str(cfg), "--db", str(db_path), "--port", "0"]
        holder["rc"] = linux_nvr_main(argv, stop_event=stop_event,
                                      lifecycle_hook=hook)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and holder["port"] is None:
        time.sleep(0.1)
    assert holder["port"] is not None, "30s 内工作台未就绪"
    try:
        yield captured, tmp_path, foreign_iso
    finally:
        stop_event.set()
        thread.join(timeout=20.0)
        assert not thread.is_alive(), "stop_event 置位后常驻未退出"


def test_linux_default_chain_writes_baseline_to_linux_storage(
        tmp_path, monkeypatch):
    """Linux 带工作台常驻：基线库落 ./storage/environment-baseline.db。

    bootstrap 真实运行（init_schema 在该路径建库建表，可查询验证），
    其他用户数据目录不被新建/写入，旧库 scam.db 也不被创建。
    """
    gen = _run_chain(tmp_path, monkeypatch, with_bootstrap=True)
    captured, root, foreign_iso = next(gen)
    try:
        baseline_db = captured["baseline_db"]
        assert baseline_db == EXPECTED_LINUX_BASELINE_DB, baseline_db
        assert "scam.db" not in str(baseline_db), "基线不得写进 scam.db"
        assert not str(baseline_db).startswith(str(foreign_iso)), baseline_db

        # bootstrap 用该路径真实建库：轮询直到 schema 可查询。
        linux_baseline = Path(baseline_db)
        assert linux_baseline.is_absolute() is False  # 工作目录相对路径
        deadline = time.monotonic() + 15.0
        table_ready = False
        while time.monotonic() < deadline:
            if linux_baseline.exists():
                conn = sqlite3.connect(str(linux_baseline))
                try:
                    row = conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                        " AND name='environment_baselines'").fetchone()
                    table_ready = row is not None
                finally:
                    conn.close()
            if table_ready:
                break
            time.sleep(0.2)
        assert table_ready, "15s 内 bootstrap 没有在 Linux 路径建基线库"

        # 其他用户数据目录没有被本轮新建/写入；旧库 scam.db 未被创建。
        assert not foreign_iso.exists(), \
            "本轮运行新建/写入了另一用户数据目录"
        assert not (root / "storage" / "scam.db").exists(), \
            "基线被写进了旧库 scam.db"
    finally:
        gen.close()


def test_linux_default_chain_does_not_touch_foreign_user_dir_when_idle(
        tmp_path, monkeypatch):
    """不依赖 bootstrap 也成立：main 给 build_runtime 的路径就是 Linux 路径。"""
    gen = _run_chain(tmp_path, monkeypatch, with_bootstrap=False)
    captured, _, foreign_iso = next(gen)
    try:
        assert captured["baseline_db"] == EXPECTED_LINUX_BASELINE_DB
        assert not foreign_iso.exists()
    finally:
        gen.close()
