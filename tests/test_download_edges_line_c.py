# -*- coding: utf-8 -*-
"""C 线：Linux ``--analyze`` 分支零 HOME 写入隔离测试。

任务书：``zcode-task-linux-download-edges.md`` 线 C。分析器打桩，
不装包、不联网、不跑真模型、不建真实事件库。

被测合同（均已读原文核对）：

- ``scam/nvr_runtime.py`` ``main``：``--analyze`` 分支在 zone 合并
  （``_merge_saved_zones``）、环境基线库、HealthRegistry、工作台之前
  提前返回；分支前置动作只有——``event_db = args.db or
  default_event_db(LINUX_NVR.default_db())``、数据目录 ``makedirs`` +
  ``.write-probe`` 写后即删、配置读取 + ``validate_venue``、
  ``_gate_problems_for_venue``，然后调**模块级** ``analyze_file``
  （monkeypatch 模块属性即可替掉）。
- ``scam/editions.py``：Linux ``default_db()`` = ``./storage/scam.db``
  （cwd 决定）。
- ``scam/platform.py``：无平台覆盖变量时
  ``app_data_dir()`` = ``~/.local/share/semantic-camera``（HOME 决定）。
- ``scam/linux_nvr.py``：``_with_linux_defaults`` 给无 ``--config``/
  ``--db`` 的调用分别前置注入 ``--config cameras.json`` 与
  ``--db <cwd>/storage/events-v3.db``（= ``default_event_db(
  LINUX_NVR.default_db())``）；无 runtime_factory 时委托
  ``nvr_runtime.main(args, edition="linux-nvr", ...)``；调用方
  传入自己的 ``stop_event`` 时不再 ``_install_stop_signals``（与
  tests/test_linux_nvr_ops.py 先例一致）。

证据档位：隔离/接线档（注入 HOME、临时工作目录、桩分析器）。不是主机验证
档，不涉及 systemd、真 RTSP/VUS、理解质量或发布门禁。
"""

from __future__ import annotations

import json
import os
import sys
import threading
from types import SimpleNamespace

import pytest

from scam.editions import LINUX_NVR
import scam.nvr_runtime as convergence_module
from scam.linux_nvr import main as linux_nvr_main

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="Linux NVR 产品合同（C 线）测试")

#: 会把缓存/数据落到 HOME 的环境变量：隔离期间一律清空。
_HOME_LEAKING_ENV_VARS = (
    "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME",
    "XDG_CACHE_HOME", "LOCALAPPDATA", "SEMANTIC_CAMERA_MODELS")


@pytest.fixture(autouse=True)
def _analyze_home_sandbox(tmp_path, monkeypatch, _isolate_user_home):
    """注入 HOME → tmp_path/home，chdir(tmp_path)，清空会碰 HOME 的缓存变量。

    显式依赖 conftest 的 ``_isolate_user_home``：它已把 HOME/XDG 指向隔离
    目录，这里在其**之后**再删一遍会碰用户目录的历史变量（防御性），
    用户目录解析只由注入的 HOME 决定。事实核查测试正是要锁这条解析链；
    显式 ``--db`` 的测试则据此断言注入 HOME 全程零新建。
    返回注入 HOME、真实 HOME（打补丁前的环境值，用于排除性断言）与工作目录。
    """
    real_home = os.environ.get("HOME")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in _HOME_LEAKING_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    return SimpleNamespace(home=home, real_home=real_home, workdir=tmp_path)


def _record_analyze_stub(calls):
    """替掉 nvr_runtime.analyze_file：记录参数并返回完成态。

    共享 main 以模块级名字调用 ``analyze_file``，monkeypatch 模块
    属性即可拦下——事件库不会被打开（真实实现里 EventStore 在
    ``analyze_file`` 内部才构造）。
    """
    def _stub(venue, path, **kwargs):
        calls.append({"venue": venue, "path": path, **kwargs})
        return {"state": "completed", "run_id": "analyze:test",
                "camera_id": "cam-1", "time_kind": "host_receive", "frames": 1}

    return _stub


def _write_venue(path, video):
    """最小合法场所档案（scam/config.py validate_venue 要求）。

    检测器 ``engine=none``：不需要 model/classes，也不会加载任何模型；
    ``source_kind=file`` 纯路径不触发网络流协议校验；分析器已打桩，不解码。
    """
    venue = {
        "cameras": [{
            "id": "cam-1",
            "source": str(video),
            "source_kind": "file",
            "enabled": True,
            "detector": {"engine": "none"},
        }],
        "l3": {"enabled": False},
    }
    path.write_text(json.dumps(venue, ensure_ascii=False), encoding="utf-8")
    return path


def _touch_video(tmp_path):
    """``--analyze`` 的假视频：touch 的空文件即可（分析器已打桩）。"""
    video = tmp_path / "media" / "clip.mp4"
    video.parent.mkdir(parents=True, exist_ok=True)
    video.write_bytes(b"")
    return video


def _home_entries(home):
    """注入 HOME 下的全部新建路径（相对、排序）；pathlib 的 rglob 含点文件。"""
    return sorted(str(entry.relative_to(home)) for entry in home.rglob("*"))


def _assert_within_workdir_only(sandbox, event_db):
    """显式 --db 的排除断言：event_db 落在 tmp 工作目录，不碰真实 HOME。"""
    assert str(event_db).startswith(str(sandbox.workdir))
    if sandbox.real_home:
        assert not str(event_db).startswith(str(sandbox.real_home))


# ---------- 1：产品入口 linux_nvr.main --analyze + 显式 --db ----------

def test_product_entry_analyze_with_db_isolates_home(
        tmp_path, monkeypatch, _analyze_home_sandbox):
    """产品入口带 ``--db``：返回 0、桩调一次、注入 HOME 零新建。

    ``linux_nvr.main`` → ``_recover_legacy_db_zero_grace``（isfile 守卫，
    空工作目录直接返回）→ ``_with_linux_defaults``（已有 ``--db`` 不再注入）
    → ``nvr_runtime.main(edition="linux-nvr")`` → ``--analyze`` 分支
    提前返回。数据目录与事件库都必须落在 tmp 工作目录，注入 HOME 零写入。
    """
    sandbox = _analyze_home_sandbox
    cfg = _write_venue(tmp_path / "cameras.json", _touch_video(tmp_path))
    db = tmp_path / "storage" / "events-v3.db"
    video = tmp_path / "media" / "clip.mp4"
    stop = threading.Event()
    calls = []
    monkeypatch.setattr(convergence_module, "analyze_file",
                        _record_analyze_stub(calls))

    rc = linux_nvr_main(
        ["--config", str(cfg), "--db", str(db), "--analyze", str(video)],
        stop_event=stop)

    assert rc == 0
    assert len(calls) == 1, "分析器（已打桩）应恰好被调一次"
    # 桩收到的 event_db 在 tmp 工作目录下，且就是调用方给的 --db。
    assert calls[0]["event_db"] == os.path.abspath(str(db))
    assert calls[0]["path"] == str(video)
    assert calls[0]["camera_id"] is None
    assert calls[0]["stop_event"] is stop
    assert calls[0]["venue"]["cameras"][0]["id"] == "cam-1"
    # 注入 HOME 下零新建（rglob 含点文件；目录也算）。
    assert _home_entries(sandbox.home) == []
    # 数据目录由 main 的 makedirs 落在 tmp 工作目录。
    assert (tmp_path / "storage").is_dir()
    _assert_within_workdir_only(sandbox, calls[0]["event_db"])


# ---------- 2：直调共享 main（edition=linux-nvr）+ 显式 --db ----------

def test_shared_main_linux_edition_analyze_with_db_isolates_home(
        tmp_path, monkeypatch, _analyze_home_sandbox):
    """任务书点名分支：直调 ``nvr_runtime.main`` 带 ``--db``。

    同参数（edition="linux-nvr"）绕过产品包装层直调共享 main：``--analyze``
    分支在 zone 合并与 baseline/HealthRegistry/工作台之前提前返回，
    除数据目录 makedirs+探针外不得触碰任何 HOME 路径。
    """
    sandbox = _analyze_home_sandbox
    cfg = _write_venue(tmp_path / "cameras.json", _touch_video(tmp_path))
    db = tmp_path / "storage" / "events-v3.db"
    video = tmp_path / "media" / "clip.mp4"
    stop = threading.Event()
    calls = []
    monkeypatch.setattr(convergence_module, "analyze_file",
                        _record_analyze_stub(calls))

    rc = convergence_module.main(
        ["--config", str(cfg), "--db", str(db), "--analyze", str(video)],
        edition="linux-nvr", stop_event=stop)

    assert rc == 0
    assert len(calls) == 1
    assert calls[0]["event_db"] == os.path.abspath(str(db))
    assert calls[0]["path"] == str(video)
    assert _home_entries(sandbox.home) == []
    assert (tmp_path / "storage").is_dir()
    _assert_within_workdir_only(sandbox, calls[0]["event_db"])


# ---------- 3：直调共享 main 不给 --db（Linux 工作目录合同）----------

def test_shared_main_linux_edition_without_db_resolves_event_db_to_linux_contract(
        tmp_path, monkeypatch, _analyze_home_sandbox):
    """直调共享 main 不给 ``--db``：event_db 走 **Linux 工作目录合同**，
    注入 HOME 零新建。

    断言桩收到的 event_db 等于
    ``os.path.abspath(default_event_db(LINUX_NVR.default_db()))``
    （即 ``<cwd>/storage/events-v3.db``），且注入 HOME 下 ``rglob`` 零新建。
    历史登记：共享装配迁入 ``nvr_runtime`` 并修复缺口 1 之前，event_db
    解析不分 edition，直调会落到用户数据目录（当时以 xfail(strict) 期望锁
    登记）；修复后本测试真实通过。
    """
    sandbox = _analyze_home_sandbox
    cfg = _write_venue(tmp_path / "cameras.json", _touch_video(tmp_path))
    video = tmp_path / "media" / "clip.mp4"
    stop = threading.Event()
    calls = []
    monkeypatch.setattr(convergence_module, "analyze_file",
                        _record_analyze_stub(calls))

    rc = convergence_module.main(
        ["--config", str(cfg), "--analyze", str(video)],
        edition="linux-nvr", stop_event=stop)

    assert rc == 0
    assert len(calls) == 1
    # 合同：不给 --db 时 event_db 走 Linux 工作目录解析
    # （default_event_db(LINUX_NVR.default_db()) = <cwd>/storage/events-v3.db，
    # 缺口 1 已在 nvr_runtime 修复）。
    assert calls[0]["event_db"] == os.path.abspath(
        convergence_module.default_event_db(LINUX_NVR.default_db()))
    # 注入 HOME 下零新建（rglob 含点文件，目录也算）。
    assert _home_entries(sandbox.home) == []
    # Linux 工作目录合同：event_db 落在 tmp 工作目录，真实 HOME 不涉及。
    _assert_within_workdir_only(sandbox, calls[0]["event_db"])


# ---------- 4：产品入口不给 --db（Linux 默认链缺省注入）----------

def test_product_entry_analyze_without_db_uses_linux_workdir_default(
        tmp_path, monkeypatch, _analyze_home_sandbox):
    """产品入口不给 ``--db``：``_with_linux_defaults`` 注入 Linux 缺省，
    落盘全部收口到 tmp 工作目录 ``./storage/``，注入 HOME 零写入。

    这是产品级零 HOME 泄漏的最强证明：包装层前置
    ``--db <cwd>/storage/events-v3.db``（读原文：``_with_linux_defaults``
    确实注入 --config 与 --db 两个缺省，且 docstring 明说用户数据目录
    ``~/.local/share/semantic-camera/…`` 不是 Linux 合同），共享 main 的
    默认解析被已注入的 ``--db`` 屏蔽。
    """
    sandbox = _analyze_home_sandbox
    cfg = _write_venue(tmp_path / "cameras.json", _touch_video(tmp_path))
    video = tmp_path / "media" / "clip.mp4"
    stop = threading.Event()
    calls = []
    monkeypatch.setattr(convergence_module, "analyze_file",
                        _record_analyze_stub(calls))

    rc = linux_nvr_main(
        ["--config", str(cfg), "--analyze", str(video)], stop_event=stop)

    assert rc == 0
    assert len(calls) == 1
    # 注入的 --db = default_event_db(LINUX_NVR.default_db())，cwd 已是
    # tmp_path，故 <cwd>/storage/events-v3.db。
    assert calls[0]["event_db"] == os.path.abspath(
        os.path.join(str(tmp_path), "storage", "events-v3.db"))
    # 注入 HOME 零新建（零 HOME 泄漏的最强证明）。
    assert _home_entries(sandbox.home) == []
    # 数据目录落在 tmp 工作目录；旧库 scam.db 不被创建（零宽限恢复是
    # isfile 守卫（_recover_legacy_db_zero_grace），不因启动而新建）。
    assert (tmp_path / "storage").is_dir()
    assert not (tmp_path / "storage" / "scam.db").exists()
