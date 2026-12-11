# -*- coding: utf-8 -*-
"""Linux 默认链整链启动对 $HOME/.local/share/semantic-camera 零写入锁定。

2026-11-30 default-home-isolation 刀。密钥、模型目录、实例根、基线库四刀
各自已独立接受路径合同；本文件补的是覆盖 `python -m scam.linux_nvr`
默认常驻入口「整链启动」的隔离锁定测试：注入独立 HOME 并在启动前后对
隔离 HOME 做逐路径快照，默认链不得在家目录新建或改写任何文件。

两个场景（均为隔离档：受控 runtime / 合成源，无真实相机、真 VUS、真 RTSP）：

- 生产 CLI 形状子进程：不带 --config/--db（走包装层 Linux 默认值插入），
  runtime_factory 注入受控收敛 runtime，SIGTERM 停机——证明包装层默认链
  （默认配置/默认事件库/旧库零宽限恢复解析/事件落库/停机）全部落工作目录；
- 共享 main 常驻段（进程内，build_runtime 换受控桩）：带工作台绑定、
  runtime.json 实例根、区域回退、基线 bootstrap 真实建库——证明这些段
  在注入 HOME 下也只写工作目录。

边界如实：

- 盒子上 $HOME/.local/share/semantic-camera 的 00:49 既有残留不拷入隔离
  HOME；隔离 HOME 里的同路径占位文件是**本测试合成的 decoy**，用来证明
  「既有文件不被改写」这一半，不是盒子残留的副本；
- 不宣布 systemd 安装、主机验证档（LINUX-CONTEXT.md §5）、24h、真 VUS、
  真机 RTSP、理解质量或交付门已闭环。
"""

from __future__ import annotations

import http.client
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import scam.nvr_runtime as convergence_module
from scam.editions import LINUX_NVR
from scam.linux_nvr import main as linux_nvr_main

pytestmark = pytest.mark.skipif(sys.platform != "linux",
                                reason="Linux 默认链零写入合同")

REPO_ROOT = Path(__file__).resolve().parent.parent

#: 与已接受基线库刀同一合同表达式：Linux 基线库 = 工作目录 ./storage/ 下的
#: 独立文件，与 ./storage/events-v3.db 同根。
EXPECTED_LINUX_BASELINE_DB = os.path.join(
    os.path.dirname(LINUX_NVR.default_db()), "environment-baseline.db")

#: Linux 服务的裸环境：不注入历史平台 / XDG / 模型覆盖环境变量。
_BARE_ENV_KEYS = ("LOCALAPPDATA", "APPDATA", "XDG_DATA_HOME",
                  "SEMANTIC_CAMERA_MODELS")


def _bare_env(home):
    """子进程环境：换 HOME、去掉历史平台/XDG/模型覆盖变量，其余继承。"""
    env = {k: v for k, v in os.environ.items() if k not in _BARE_ENV_KEYS}
    env.update({"HOME": str(home), "PYTHONUNBUFFERED": "1",
                "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
    return env


def _fake_home(root):
    """隔离 HOME + 合成 decoy：.local/share/semantic-camera/secrets.json。

    decoy 内容与 mtime 都是本测试写死的旧值（合成占位，非盒子 00:49 残留
    的拷贝），用于证明默认链不改写既有文件。
    """
    home = Path(root)
    target = home / ".local" / "share" / "semantic-camera"
    target.mkdir(parents=True)
    decoy = target / "secrets.json"
    decoy.write_bytes(b"decoy-before-run\n")
    old_ns = 1_600_000_000_000_000_000  # 固定旧 mtime（合成，非真实残留）
    os.utime(decoy, ns=(old_ns, old_ns))
    os.utime(target, ns=(old_ns, old_ns))
    return home


def _snapshot(root):
    """隔离 HOME 的逐路径快照：相对路径 → (size, mtime_ns)。"""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            st = path.lstat()
            out[str(path.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return out


def _venue():
    """无规则、无检测器；增量理解（缓存复用）与增强显式关闭。"""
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


def _assert_home_untouched(fake_home, before):
    """启动前后隔离 HOME 快照必须逐字节一致（无新建、无改写）。"""
    after = _snapshot(fake_home)
    created = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(
        key for key in set(before) & set(after) if before[key] != after[key])
    assert not created, f"默认链在隔离 HOME 新建了: {created}"
    assert not removed, f"默认链删除了隔离 HOME 既有条目: {removed}"
    assert not changed, f"默认链改写了隔离 HOME 既有条目: {changed}"
    decoy = fake_home / ".local" / "share" / "semantic-camera" / "secrets.json"
    assert decoy.read_bytes() == b"decoy-before-run\n", "decoy 内容被改写"
    mode = decoy.stat().st_mtime_ns
    assert mode == 1_600_000_000_000_000_000, "decoy mtime 被改写"


# ---------- 场景 A：生产 CLI 形状，默认参数整链启动（子进程） ----------

_DRIVER_TEMPLATE = '''
"""默认链零写入驱动：受控 runtime 注入，生产 CLI 形状不变（无 --db）。"""
import sys
import time

sys.path.insert(0, {repo!r})

import numpy as np

from scam.linux_nvr import main
from scam.observation import Observation
from scam.nvr_runtime import ConvergenceRuntime


class _SyntheticAdapter:
    """受控合成源：亮暗交替出帧 + 运动观察（隔离验收，非真实相机/VUS）。"""

    camera_id = None
    run_id = "run:gate:home-isolation"

    def __init__(self, camera_id):
        self.camera_id = camera_id
        self._n = 0

    def read_frame(self):
        self._n += 1
        time.sleep(0.1)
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
    runtime = ConvergenceRuntime(
        cameras, event_db=event_db,
        adapter_factory=lambda camera: _SyntheticAdapter(camera["id"]),
        media_runs=media_runs,
        stop_event=kwargs.get("stop_event"),
        merge_gap_s=kwargs.get("merge_gap_s", 10.0),
        quiesce_s=kwargs.get("quiesce_s", 30.0))
    print("[driver] event_db=%s" % event_db, flush=True)
    print("[driver] understanding_provider=%s"
          % (getattr(runtime, "understanding_provider", None),), flush=True)
    return runtime


if __name__ == "__main__":
    # 不带任何参数：--config / --db 由包装层按 Linux 合同补默认值。
    sys.exit(main(sys.argv[1:], runtime_factory=_factory))
'''


def test_default_chain_startup_writes_nothing_under_home(tmp_path):
    """默认入口整链启动：隔离 HOME 逐路径快照前后一致，真值全落工作目录。"""
    work = tmp_path / "work"
    work.mkdir()
    fake_home = _fake_home(tmp_path / "home")
    before = _snapshot(fake_home)

    driver = work / "home_isolation_driver.py"
    driver.write_text(_DRIVER_TEMPLATE.format(repo=str(REPO_ROOT)),
                      encoding="utf-8")
    (work / "cameras.json").write_text(
        json.dumps(_venue(), ensure_ascii=False), encoding="utf-8")
    out_path = tmp_path / "stdout.log"
    err_path = tmp_path / "stderr.log"

    exit_code = None
    with out_path.open("wb") as out, err_path.open("wb") as err:
        proc = subprocess.Popen(
            [sys.executable, "-u", str(driver)],
            cwd=str(work), stdout=out, stderr=err, env=_bare_env(fake_home))
        try:
            # 1) 纯默认参数也要进入常驻（包装层默认值插入生效）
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
            assert started, "30s 内默认链常驻未启动"

            # 2) 主链真实在跑：合成源观察持续落事件库
            db_path = work / "storage" / "events-v3.db"
            deadline = time.time() + 20.0
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise AssertionError(
                        f"常驻期间进程退出 rc={proc.returncode}")
                try:
                    from scam.event_store import EventStore
                    with EventStore(str(db_path)) as store:
                        count = store.conn.execute(
                            "SELECT COUNT(*) FROM observations").fetchone()[0]
                    if count >= 3:
                        break
                except Exception:
                    pass
                time.sleep(0.3)
            else:
                raise AssertionError("20s 内事件库没有观察落库")
        finally:
            # 3) SIGTERM → 正常停机路径退出 0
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

    # 4) 整链零写入：隔离 HOME 快照前后逐路径一致
    _assert_home_untouched(fake_home, before)

    # 5) 默认真值落工作目录：默认事件库、无旧库、无实例根文件、无 models/
    assert (work / "storage" / "events-v3.db").is_file(), \
        "默认事件库没有落 ./storage/events-v3.db"
    assert not (work / "storage" / "scam.db").exists(), \
        "默认链新建了旧库 scam.db（零宽限恢复只收口既有库，不得新建）"
    assert not (work / "storage" / "runtime.json").exists(), \
        "factory 路径无工作台，不应写实例根 runtime.json"
    assert not (work / "models").exists(), "默认链新建了模型目录 models/"
    assert not (fake_home / "models").exists()

    # 6) 可读日志：默认事件库路径、无理解模型（增量默认关闭）、无旧链痕迹
    expected_db = str((work / "storage" / "events-v3.db").resolve())
    assert f"[driver] event_db={expected_db}" in stdout, stdout
    assert "[driver] understanding_provider=None" in stdout, stdout
    assert "收到停止请求，进入停机路径" in logs
    assert "已停止；线程未退出 []" in logs
    assert "SlowWorker" not in logs, logs
    assert "云端理解已启用" not in logs, logs

    from scam.event_store import EventStore
    with EventStore(str(work / "storage" / "events-v3.db")) as store:
        total = store.conn.execute(
            "SELECT COUNT(*) FROM observations").fetchone()[0]
        open_rows = store.conn.execute(
            "SELECT COUNT(*) FROM events WHERE state='open'").fetchone()[0]
    assert total >= 3, "合成源观察没有落库"
    assert open_rows == 0, "停机后仍有开放事件"


# ---------- 场景 B：共享 main 常驻段（工作台/实例根/区域回退/基线） ----------

class _StubRuntime:
    """受控 runtime：只提供共享 main 常驻段需要的面（与基线库刀同一手法）。

    baseline_db_path 挂上 main 给的真实路径，让 _auto_establish_baselines
    按 main 的落点真实建库建表（文件落点与 schema 由 bootstrap 自己写，
    桩不伪造）。
    """

    def __init__(self):
        self.stop_event = threading.Event()
        self.baseline_db_path = None

    def start(self):
        return self

    def stop(self):
        return []

    def status(self):
        return {"errors": []}

    def snapshot(self):
        return {"cameras": []}


def test_shared_main_resident_keeps_home_clean_and_truths_in_cwd(
        tmp_path, monkeypatch):
    """共享 main 常驻段在注入 HOME 下：家目录零写入，真值落工作目录。

    默认参数（无 --config/--db）经包装层插入 Linux 默认值；工作台绑定
    （runtime.json 实例根）、区域回退、环境基线 bootstrap 真实建库都在
    隔离 cwd 内完成。
    """
    work = tmp_path / "work"
    work.mkdir()
    fake_home = _fake_home(tmp_path / "home")
    before = _snapshot(fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    for key in _BARE_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(work)

    captured = {}
    holder = {"port": None, "rc": None}

    def fake_build_runtime(venue, cameras, *, event_db, baseline_db=None,
                           health_registry=None, **kwargs):
        captured["baseline_db"] = baseline_db
        stub = _StubRuntime()
        stub.baseline_db_path = baseline_db
        return stub

    monkeypatch.setattr(convergence_module, "build_runtime",
                        fake_build_runtime)

    (work / "cameras.json").write_text(
        json.dumps(_venue(), ensure_ascii=False), encoding="utf-8")

    stop_event = threading.Event()

    def hook(event, **fields):
        if event == "http_ready":
            holder["port"] = fields.get("port")

    def runner():
        # 不带 --config/--db：包装层按 Linux 合同补默认值（cwd 相对）。
        holder["rc"] = linux_nvr_main(["--port", "0"],
                                      stop_event=stop_event,
                                      lifecycle_hook=hook)

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline and holder["port"] is None:
        time.sleep(0.1)
    assert holder["port"] is not None, "30s 内工作台未就绪"
    try:
        # 工作台真实可读：Linux edition 常驻 /api/health 附 watchdog
        conn = http.client.HTTPConnection("127.0.0.1", holder["port"],
                                          timeout=5.0)
        conn.request("GET", "/api/health")
        resp = conn.getresponse()
        body = json.loads(resp.read().decode("utf-8"))
        conn.close()
        assert resp.status == 200
        assert body["watchdog"]["count"] == 1

        # main 交给 build_runtime 的基线库路径 = Linux 合同路径
        assert captured["baseline_db"] == EXPECTED_LINUX_BASELINE_DB, \
            captured["baseline_db"]
        assert not os.path.isabs(captured["baseline_db"])
        assert "scam.db" not in str(captured["baseline_db"])

        # bootstrap 真实建库：轮询到 schema 可查询（落点=工作目录）
        baseline_db = work / "storage" / "environment-baseline.db"
        deadline = time.monotonic() + 15.0
        table_ready = False
        while time.monotonic() < deadline:
            if baseline_db.exists():
                conn = sqlite3.connect(str(baseline_db))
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
        assert table_ready, "15s 内 bootstrap 没有在工作目录建基线库"
    finally:
        stop_event.set()
        thread.join(timeout=20.0)
        assert not thread.is_alive(), "stop_event 置位后常驻未退出"

    assert holder["rc"] == 0, holder["rc"]

    # 整链零写入：隔离 HOME 快照前后逐路径一致
    _assert_home_untouched(fake_home, before)

    # 真值在工作目录：实例根=工作目录（runtime.json）、基线库、事件库目录
    runtime_json = work / "storage" / "runtime.json"
    assert runtime_json.is_file(), "实例根 runtime.json 没有落工作目录 storage/"
    published = json.loads(runtime_json.read_text(encoding="utf-8"))
    assert published["port"] == holder["port"], published
    assert published["host"] == "127.0.0.1"
    assert not (work / "storage" / "scam.db").exists(), \
        "区域回退不得新建旧库 scam.db（isfile 守卫）"
    assert not (fake_home / "models").exists()
    assert os.path.basename(captured["baseline_db"]) == \
        "environment-baseline.db"
    assert os.path.dirname(captured["baseline_db"]) == \
        os.path.dirname(LINUX_NVR.default_db())


# ---------- 路径合同：默认真值解析在注入 HOME 下不指向家目录 ----------

def test_default_truth_paths_stay_out_of_home(tmp_path, monkeypatch):
    """默认链各落点解析（注入 HOME + 隔离 cwd）全部相对工作目录。

    与已接受四刀同一合同表达：事件库/旧库、基线库、密钥、模型目录、
    实例根都由 WorkingDirectory 决定；家目录下的 semantic-camera 落点
    不属于 Linux 默认链。
    """
    fake_home = _fake_home(tmp_path / "home")
    monkeypatch.setenv("HOME", str(fake_home))
    for key in _BARE_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)

    from scam.instance_lock import entry_root
    from scam.model_registry import models_root
    from scam.secrets import _secrets_dir, secrets_path
    from scam.nvr_runtime import _cache_reuse_switch, default_event_db

    # 旧库与事件库：默认相对 ./storage/，绝对解析落在工作目录
    legacy = LINUX_NVR.default_db()
    assert legacy == os.path.join(".", "storage", "scam.db")
    assert not os.path.isabs(legacy)
    events = default_event_db(legacy)
    assert os.path.basename(events) == "events-v3.db"
    assert os.path.dirname(os.path.abspath(events)) == \
        str(Path(tmp_path) / "storage")

    # 基线库：./storage/ 独立文件，不进 scam.db
    assert EXPECTED_LINUX_BASELINE_DB == \
        os.path.join(".", "storage", "environment-baseline.db")
    assert not os.path.isabs(EXPECTED_LINUX_BASELINE_DB)

    # 密钥：相对 storage/
    assert _secrets_dir() == Path("storage")
    assert secrets_path() == Path("storage") / "secrets.json"
    assert not os.path.isabs(str(secrets_path()))

    # 模型目录：工作目录相对 models/
    assert models_root() == Path("models")
    assert not models_root().is_absolute()

    # 实例根：无 --db（包装层已给默认 --db）时=工作目录
    assert entry_root(["--db", "storage/events-v3.db"]) == \
        Path(tmp_path).resolve()

    # 增量理解（缓存复用）默认关闭的两种产品口径
    assert _cache_reuse_switch(
        {"confirmation": {"cache_reuse_enabled": False}}, {}) is False
    assert _cache_reuse_switch({}, {"policy_defaults": "generic"}) is False
