"""linux_unit 渲染器契约：键位必需 + 单一真值（静态模板/安装脚本不得各写一份 unit）。

公开测试（跨平台）：各平台 CI 都必须通过。
服务级行为冒烟见 test_linux_service_smoke.py（仅 Linux）。

默认链对齐合同（2026-11-30 unit 刀）：
- ExecStart 是 `python -m scam.linux_nvr`（当前生产默认收敛链入口）；
  unit 不出现 --legacy / nvr.main（旧运行时只是显式对照路径）。
- 停机合同：systemd 对 Type=simple 停机默认发 SIGTERM；unit 显式写
  KillSignal=SIGTERM 只是把既有默认写成明文，入口端 scam.linux_nvr 的
  SIGINT/SIGTERM 处理器把信号转成 stop_event 走有界停机路径。
- 存储落点合同：WorkingDirectory 决定 Linux 默认 ./storage/… 落点
  （事件库 events-v3.db、基线库 environment-baseline.db、旧库/区域回退
  scam.db 同根）。unit 文本不写死这些文件名——由 WorkingDirectory +
  产品默认值决定；基线库是独立文件，不写进 scam.db，也不写用户数据目录。
"""

import os
import sys
from pathlib import Path

import pytest

from scam.linux_unit import main, render_unit

ROOT = Path(__file__).resolve().parents[1]

#: 用户数据目录特征（unit 不得含）；"semantic-camera" 作为目录名只出现在
#: 历史用户目录落点里，unit 由 WorkingDirectory 决定落点。
FOREIGN_USER_DIR_MARKERS = ("~/.local", "/.local/share", "LOCALAPPDATA",
                            "AppData", "semantic-camera", "\\")
#: 存储文件名不进 unit 文本：落点由 WorkingDirectory + 产品默认值决定。
STORAGE_FILENAMES = ("events-v3.db", "scam.db", "environment-baseline.db")


def test_unit_contains_required_keys():
    unit = render_unit(user="nvr-admin", workdir="/opt/scam")
    assert "User=nvr-admin" in unit                      # 显式用户，禁止 %i 占位符
    assert "%i" not in unit
    assert "WorkingDirectory=/opt/scam" in unit          # 绝对工作目录
    assert "ExecStart=/opt/scam/.venv/bin/python -m scam.linux_nvr" in unit
    assert "Restart=always" in unit
    assert "RestartSec=5" in unit
    assert "Environment=PYTHONUNBUFFERED=1" in unit       # journalctl 实时可见
    assert "Wants=network-online.target" in unit          # 等待网络就绪
    assert "After=network-online.target" in unit
    assert "[Install]" in unit
    assert "WantedBy=multi-user.target" in unit


def test_unit_explicit_python_override_is_absolute():
    unit = render_unit(user="u", workdir="/opt/scam", python="/usr/bin/python3")
    assert "ExecStart=/usr/bin/python3 -m scam.linux_nvr" in unit


def test_unit_rejects_placeholder_or_empty_user():
    with pytest.raises(ValueError):
        render_unit(user="%i", workdir="/opt/scam")
    with pytest.raises(ValueError):
        render_unit(user="", workdir="/opt/scam")
    with pytest.raises(ValueError):
        render_unit(user="  ", workdir="/opt/scam")


def test_unit_rejects_relative_and_dotdot_workdir():
    with pytest.raises(ValueError):
        render_unit(user="u", workdir="scam")
    with pytest.raises(ValueError):
        render_unit(user="u", workdir="/opt/../etc")


def test_cli_renders_to_stdout(capsys):
    assert main(["render", "--user", "u1", "--workdir", "/opt/scam"]) == 0
    out = capsys.readouterr().out
    assert "User=u1" in out
    assert "-m scam.linux_nvr" in out


def test_cli_defaults_to_environment_user(monkeypatch, capsys):
    monkeypatch.setenv("USER", "service-owner")
    assert main(["render", "--workdir", "/opt/scam"]) == 0
    assert "User=service-owner" in capsys.readouterr().out


def test_single_truth_install_script_has_no_embedded_unit():
    text = (ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")
    assert "[Unit]" not in text, \
        "install.sh 不得内嵌第二份 unit（单一真值 = linux_unit 渲染器）"
    assert "scam.linux_unit render" in text, "install.sh 必须经渲染器取得 unit"


def test_legacy_static_template_is_deprecated_pointer():
    text = (ROOT / "deploy" / "scam-nvr.service").read_text(encoding="utf-8")
    assert "[Unit]" not in text, \
        "静态 unit 模板必须废弃，防止与渲染器形成双真值"
    assert "linux_unit" in text


# ---- 默认链对齐合同（2026-11-30 unit 刀） ----

def test_unit_execstart_is_default_convergence_entry():
    """ExecStart 是默认收敛链入口；unit 不夹带旧运行时路径。"""
    unit = render_unit(user="nvr-admin", workdir="/opt/scam")
    execstart = [line for line in unit.splitlines()
                 if line.startswith("ExecStart=")]
    assert len(execstart) == 1
    assert execstart[0].endswith("-m scam.linux_nvr")
    assert "--legacy" not in unit, "unit 不得走旧运行时对照路径"
    assert "nvr.main" not in unit


def test_unit_stop_contract_is_explicit_sigterm():
    """停机合同显式化：KillSignal=SIGTERM 只是写出 Type=simple 既有默认。"""
    unit = render_unit(user="nvr-admin", workdir="/opt/scam")
    assert "Type=simple" in unit
    assert "KillSignal=SIGTERM" in unit
    # 不许改成别的信号：KillSignal 只允许这一处且取值固定。
    kill_signals = [line for line in unit.splitlines()
                    if line.startswith("KillSignal=")]
    assert kill_signals == ["KillSignal=SIGTERM"]


def test_unit_has_restart_and_absolute_workdir_and_user():
    unit = render_unit(user="nvr-admin", workdir="/opt/scam")
    assert "Restart=always" in unit
    assert "WorkingDirectory=/opt/scam" in unit
    assert "User=nvr-admin" in unit


def test_unit_carries_no_user_dir_paths():
    """unit 不含用户数据目录特征（含反斜杠路径）。"""
    unit = render_unit(user="nvr-admin", workdir="/opt/scam")
    for marker in FOREIGN_USER_DIR_MARKERS:
        assert marker not in unit, marker


def test_unit_does_not_hardcode_storage_filenames():
    """unit 不写死存储文件名：落点由 WorkingDirectory + 产品默认值决定。"""
    unit = render_unit(user="nvr-admin", workdir="/opt/scam")
    for name in STORAGE_FILENAMES:
        assert name not in unit, name


def test_workingdirectory_decides_linux_storage_landing():
    """存储落点合同：Linux 默认库相对工作目录（=unit WorkingDirectory）。

    三个默认库同根 storage/：旧库/区域回退 scam.db（LINUX_NVR.default_db，
    相对路径由 WorkingDirectory 决定）、事件库 events-v3.db、基线库
    environment-baseline.db（独立文件，不写进 scam.db）。事件库与基线库
    的相对落点合同已分别由 tests/test_linux_nvr_entry.py（events-v3.db）
    与 tests/test_linux_baseline_db.py（environment-baseline.db，且断言
    scam.db 未被创建）锁定；这里锁「unit 不写死文件名 + 旧库相对根」。
    """
    from scam.editions import LINUX_NVR

    legacy_db = LINUX_NVR.default_db()
    assert not os.path.isabs(legacy_db), \
        "Linux 旧库默认必须相对工作目录，由 unit WorkingDirectory 决定落点"
    assert legacy_db.endswith("scam.db")
    assert os.path.basename(os.path.dirname(legacy_db)) == "storage"
