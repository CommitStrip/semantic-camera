"""desktop_session 渲染器契约：单一真值 + 纯渲染无副作用 + 会话必经合成器。

公开测试（跨平台）：各平台 CI 都必须通过。

无桌面机「开机直进产品桌面」的 cage 主选会话、weston kiosk-shell 备选
会话、getty 自动登录 drop-in 与 seatd 备注都从 scam.desktop_session 同一
组渲染函数取得（装机落盘由真机流程用 shell 重定向完成，模块不落盘）。
模板面向无桌面环境的 NVR 整机：本开发机（容器、已有图形会话）不构成其
验证环境，KMS/logind/真实输入/开机链需无桌面真机验证——渲染文本必须
自带该边界声明。
"""

import subprocess
import sys
from pathlib import Path

import pytest

from scam.desktop_session import (
    main,
    render_autologin_dropin,
    render_cage_session,
    render_seatd_note,
    render_weston_session,
)

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "scam" / "desktop_session.py"

#: 渲染产物禁词：会话必须经合成器（cage/weston kiosk），不得夹带桌面栈
#: 组件，也不得写合成器外的裸 KMS 直出（PySide6 pip wheel 缺 GBM 支持库，
#: 该路径在无桌面真机不可用）。
FORBIDDEN_RENDER_TOKENS = ("gnome", "kde", "plasma", "eglfs")

#: 模块源码禁词：纯渲染无副作用——不安装包、不派生进程、不 shell 出去。
FORBIDDEN_SOURCE_SNIPPETS = ("apt-get install", "subprocess", "os.system")


def _all_renders():
    """四个渲染结果的元组（默认参数组合）。"""
    return (
        render_cage_session(user="nvr-admin", workdir="/opt/scam"),
        render_weston_session(user="nvr-admin", workdir="/opt/scam"),
        render_autologin_dropin(user="nvr-admin", tty="tty1"),
        render_seatd_note(),
    )


# ---- 渲染内容断言 ----

def test_cage_renders_kiosk_session_with_default_python():
    script = render_cage_session(user="nvr-admin", workdir="/opt/scam")
    assert script.startswith("#!/bin/sh")
    assert "cage" in script
    assert "exec cage -- " in script
    assert ("/opt/scam/.venv/bin/python -m scam.linux_desktop"
            " --root /opt/scam --host 127.0.0.1 --port 8600") in script
    assert "QT_QPA_PLATFORM=wayland" in script


def test_cage_absolute_python_and_port_override():
    script = render_cage_session(user="u", workdir="/opt/scam",
                                 python="/usr/bin/python3", port=8601)
    assert ("/usr/bin/python3 -m scam.linux_desktop"
            " --root /opt/scam --host 127.0.0.1 --port 8601") in script
    assert "/opt/scam/.venv" not in script, "显式 python 后不得残留缺省路径"


def test_cage_declares_vt_binding_and_rejects_bad_vt():
    script = render_cage_session(user="u", workdir="/opt/scam", vt="VT7")
    assert "VT7" in script
    assert "/dev/tty7" in script
    with pytest.raises(ValueError):
        render_cage_session(user="u", workdir="/opt/scam", vt="seat0")
    with pytest.raises(ValueError):
        render_cage_session(user="u", workdir="/opt/scam", vt="VT0")


def test_weston_renders_kiosk_shell_fallback():
    script = render_weston_session(user="nvr-admin", workdir="/opt/scam")
    assert script.startswith("#!/bin/sh")
    assert "weston" in script
    assert "kiosk-shell" in script
    assert "--shell=kiosk-shell.so" in script
    assert ("-m scam.linux_desktop"
            " --root /opt/scam --host 127.0.0.1 --port 8600") in script
    assert "QT_QPA_PLATFORM=wayland" in script
    assert "/opt/scam/.venv/bin/python -m scam.linux_desktop" in script


def test_autologin_dropin_overrides_getty_execstart():
    dropin = render_autologin_dropin(user="nvr-admin", tty="tty1")
    assert "getty@tty1.service.d/autologin.conf" in dropin
    assert "[Service]" in dropin
    assert "ExecStart=-/sbin/agetty -a nvr-admin --noclear %I $TERM" in dropin
    assert "仅适用于 systemd-logind 真机" in dropin
    override = render_autologin_dropin(user="svc-nvr", tty="tty3")
    assert "-a svc-nvr" in override
    assert "getty@tty3" in override


def test_seatd_note_mentions_seatd_and_seat_group():
    note = render_seatd_note()
    assert "seatd" in note
    assert "seat 组" in note
    assert "usermod -aG seat" in note


# ---- 合同断言 ----

def test_renders_carry_headless_real_machine_banner():
    """每个渲染结果首部带真机验证边界声明（「无桌面真机验证」注释）。"""
    for text in _all_renders():
        assert "无桌面真机验证" in text


def test_rendered_text_has_no_desktop_stack_or_eglfs_tokens():
    """渲染文本禁桌面栈组件名与 eglfs 直出（大小写不敏感）。"""
    lowered = [text.lower() for text in _all_renders()]
    for token in FORBIDDEN_RENDER_TOKENS:
        for text in lowered:
            assert token not in text, token


def test_session_scripts_go_through_compositor():
    """两个会话脚本都必须显式经 Wayland 合成器（cage / weston），无直出。"""
    for script in (render_cage_session(user="u", workdir="/opt/scam"),
                   render_weston_session(user="u", workdir="/opt/scam")):
        assert "XDG_SESSION_TYPE=wayland" in script
        assert "QT_QPA_PLATFORM=wayland" in script


def test_module_source_is_pure_render_without_side_effects():
    """模块源码不安装包、不派生进程、不 shell 出去（只渲染字符串）。"""
    source = MODULE.read_text(encoding="utf-8")
    for snippet in FORBIDDEN_SOURCE_SNIPPETS:
        assert snippet not in source, snippet


def test_validation_rejects_bad_params():
    with pytest.raises(ValueError):
        render_cage_session(user="", workdir="/opt/scam")
    with pytest.raises(ValueError):
        render_cage_session(user="%i", workdir="/opt/scam")
    with pytest.raises(ValueError):
        render_cage_session(user="u", workdir="opt/scam")
    with pytest.raises(ValueError):
        render_cage_session(user="u", workdir="/opt/../etc")
    with pytest.raises(ValueError):
        render_weston_session(user="u", workdir="relative")
    with pytest.raises(ValueError):
        render_weston_session(user="u", workdir="/opt/scam", port=0)
    with pytest.raises(ValueError):
        render_autologin_dropin(user="")
    with pytest.raises(ValueError):
        render_autologin_dropin(user="u", tty="tty 1")


# ---- CLI / 模块直达 ----

def test_main_prints_all_renders_to_stdout(capsys):
    assert main(["--user", "u1", "--workdir", "/opt/scam"]) == 0
    out = capsys.readouterr().out
    assert "cage" in out
    assert "weston" in out
    assert "-a u1" in out
    assert "seatd" in out
    assert "-m scam.linux_desktop" in out


def test_main_defaults_to_environment_user(monkeypatch, capsys):
    monkeypatch.setenv("USER", "service-owner")
    assert main(["--workdir", "/opt/scam"]) == 0
    assert "-a service-owner" in capsys.readouterr().out


def test_main_rejects_invalid_workdir(capsys):
    assert main(["--workdir", "relative/path"]) == 2
    assert "workdir" in capsys.readouterr().err


def test_module_entry_smoke_via_subprocess():
    """scam 顶层新模块必须可直达：全新解释器 -m scam.desktop_session 退出码 0。"""
    proc = subprocess.run([sys.executable, "-m", "scam.desktop_session"],
                          cwd=str(ROOT), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "cage" in proc.stdout
    assert "无桌面真机验证" in proc.stdout
