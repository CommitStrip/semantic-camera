"""Linux NVR 默认链 SIGTERM 常驻 smoke（仅 Linux 运行）。

启动默认入口 `python -m scam.linux_nvr`（非 --legacy）的短时常驻：受控
runtime（合成源 adapter 注入 runtime_factory，无真实相机/RTSP/VUS），
对进程发 SIGTERM，进程应进入停机路径（runtime.stop 有界收尾）并退出 0，
留下可读日志。这证明的是默认入口的信号停机路径，不是 systemd 安装/
enabled、真机 RTSP 或 24h 证据；也不代表理解质量。

`--legacy` 旧运行时的服务级 smoke 见 test_linux_service_smoke.py（显式
--legacy，不冒充新链）。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux",
                                reason="服务级 smoke 仅在 Linux 运行")

REPO_ROOT = Path(__file__).resolve().parent.parent

_DRIVER_TEMPLATE = '''
"""默认入口常驻 smoke 驱动：受控 runtime 注入，生产 CLI 形状不变。"""
import sys
import time

sys.path.insert(0, {repo!r})

import numpy as np

from scam.linux_nvr import main
from scam.observation import Observation
from scam.nvr_runtime import ConvergenceRuntime


class _SyntheticAdapter:
    """受控合成源：亮暗交替出帧 + 运动观察（隔离验收，非真实相机/VUS）。"""

    camera_id = None          # 由工厂按相机覆盖
    run_id = "run:gate:sigterm-smoke"

    def __init__(self, camera_id):
        self.camera_id = camera_id
        self._n = 0

    def read_frame(self):
        self._n += 1
        time.sleep(0.1)       # 自身节流：真实适配器由 source.read 阻塞节流
        bright = (self._n // 5) % 2 == 0
        frame = np.full((360, 640, 3), 200 if bright else 10, np.uint8)
        ts = time.time()
        observations = []
        if bright:
            observations.append(Observation.build(
                camera_id=self.camera_id, run_id=self.run_id, kind="motion",
                observed_at=ts, time_kind="host_receive",
                payload={{"motion_ratio": 0.5}}))
        return True, frame, observations, ts

    def close(self):
        pass


def _factory(venue, cameras, *, event_db, media_runs, **kwargs):
    return ConvergenceRuntime(
        cameras, event_db=event_db,
        adapter_factory=lambda camera: _SyntheticAdapter(camera["id"]),
        media_runs=media_runs,
        stop_event=kwargs.get("stop_event"),
        merge_gap_s=kwargs.get("merge_gap_s", 10.0),
        quiesce_s=kwargs.get("quiesce_s", 30.0))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], runtime_factory=_factory))
'''


def _venue():
    return {
        "version": "0.3",
        "cameras": [{
            "id": "gate",
            "enabled": True,
            "source": "unused",
            "source_kind": "rtsp",
            "detector": {"engine": "none"},
            "zones": [],
            "schedule": [{"from": "00:00", "to": "23:59"}],
        }],
        "l3": {"enabled": False,
               "confirmation": {"cache_reuse_enabled": False}},
        "enhancement": {"enabled": False},
    }


def _observations(db_path):
    from scam.event_store import EventStore
    with EventStore(str(db_path)) as store:
        return store.conn.execute(
            "SELECT COUNT(*) FROM observations").fetchone()[0]


def test_default_chain_sigterm_resident_smoke(tmp_path):
    driver = tmp_path / "sigterm_smoke_driver.py"
    driver.write_text(
        _DRIVER_TEMPLATE.format(repo=str(REPO_ROOT)), encoding="utf-8")
    cfg = tmp_path / "cameras.json"
    cfg.write_text(json.dumps(_venue(), ensure_ascii=False),
                   encoding="utf-8")
    db_path = tmp_path / "storage" / "events-v3.db"
    out_path = tmp_path / "stdout.log"
    err_path = tmp_path / "stderr.log"

    env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONUTF8": "1",
           "PYTHONIOENCODING": "utf-8"}
    exit_code = None
    with out_path.open("wb") as out, err_path.open("wb") as err:
        proc = subprocess.Popen(
            [sys.executable, "-u", str(driver),
             "--config", str(cfg), "--db", str(db_path)],
            cwd=str(tmp_path), stdout=out, stderr=err, env=env)
        try:
            # 1) 进程不早退：默认入口进入常驻（受控 runtime 注入）
            deadline = time.time() + 30.0
            started = False
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise AssertionError(
                        f"默认入口提前退出 rc={proc.returncode}")
                text = out_path.read_text(encoding="utf-8", errors="replace")
                if "已启动 1 路相机" in text:
                    started = True
                    break
                time.sleep(0.2)
            assert started, "30s 内常驻未启动（无 [Linux NVR] 已启动 日志）"

            # 2) 常驻主链真实在跑：合成源持续产出观察并落事件库
            deadline = time.time() + 20.0
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise AssertionError(
                        f"常驻期间进程退出 rc={proc.returncode}")
                try:
                    if _observations(db_path) >= 3:
                        break
                except Exception:
                    pass
                time.sleep(0.3)
            else:
                raise AssertionError("20s 内事件库没有观察落库")
        finally:
            # 3) SIGTERM → 进入停机路径并退出（10s 观察窗 + 有界收尾余量）
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
                try:
                    exit_code = proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                    raise AssertionError("SIGTERM 后 15s 未退出")
            else:
                exit_code = proc.returncode

    assert exit_code == 0, f"退出码非 0：{exit_code}"
    stdout = out_path.read_text(encoding="utf-8", errors="replace")
    stderr = err_path.read_text(encoding="utf-8", errors="replace")
    logs = stdout + stderr
    # 4) 可读日志：停机路径两条关键行都在
    assert "收到停止请求，进入停机路径" in logs
    assert "已停止；线程未退出 []" in logs
    # 5) 默认链不得夹带旧运行时痕迹（--legacy 才有旧 SlowWorker）
    assert "SlowWorker" not in logs, logs
    # 6) 事件库收口：停机路径闭合全部开放事件（正常停机 end_reason）
    from scam.event_store import EventStore
    with EventStore(str(db_path)) as store:
        open_rows = store.conn.execute(
            "SELECT COUNT(*) FROM events WHERE state='open'").fetchone()[0]
        total = store.conn.execute(
            "SELECT COUNT(*) FROM events").fetchone()[0]
    assert total >= 1, "常驻期间没有任何事件落库"
    assert open_rows == 0, "SIGTERM 停机后仍有开放事件"
