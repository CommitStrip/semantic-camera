"""scam.desktop_session —— 无桌面机「开机直进产品桌面」会话模板渲染源。

单一真值：cage 主选会话、weston kiosk-shell 备选会话、getty 自动登录
drop-in 与 seatd 备注的模板文本都由本模块同一组渲染函数取得；装机落盘与
执行由真机流程用 shell 重定向完成，本模块只渲染——不落盘、不执行命令、
不安装软件包，因此不持有任何文件写路径，也不 import 任何进程执行设施。

适用边界：本模板面向无桌面环境的 NVR 整机（不带 GNOME/KDE 桌面栈；最小
栈 = cage Wayland kiosk 合成器 + PySide6 产品桌面 QT_QPA_PLATFORM=wayland；
备选 weston kiosk-shell；真机 seat 由 systemd-logind 管，无 systemd 机器补
seatd）。PySide6 pip wheel 的裸 KMS 直出缺 GBM 支持库，会话必须经合成器，
本渲染器因此不提供任何合成器之外的显示直出路径。本开发机（容器、已有
图形会话）不构成其验证环境；KMS/logind/真实输入/开机链需无桌面真机验证。

产品桌面命令形态（scam.linux_desktop 由产品线自身模块提供，这里只渲染
命令字符串，不 import 它）：

    {python} -m scam.linux_desktop --root {workdir} --host 127.0.0.1 --port 8600

用法：

    python -m scam.desktop_session [--user u] [--workdir /opt/scam]
        [--python /abs/python] [--port 8600] [--vt VT1] [--tty tty1]
"""

import argparse
import getpass
import os
import posixpath
import sys

#: 每个渲染结果首部的一行边界注释（验证环境声明）。
ENVIRONMENT_BANNER = (
    "# 本模板面向「无桌面环境的 NVR 整机」：本开发机（容器、已有图形会话）"
    "不构成其验证环境；KMS/logind/真实输入/开机链需无桌面真机验证。"
)

#: 产品桌面回环监听地址（渲染为固定字面量，不读网络配置）。
DESKTOP_HOST = "127.0.0.1"


def _check_user(user):
    """校验并归一会话用户：非空、无空白、无 systemd 模板占位符。"""
    user = (user or "").strip()
    if not user or "%" in user:
        raise ValueError("user 必须为非空且不含 systemd 模板占位符")
    if any(ch.isspace() for ch in user):
        raise ValueError("user 不得含空白（渲染产物是 shell/unit 命令行文本）")
    return user


def _check_workdir(workdir):
    """systemd/cage 只消费 POSIX 路径：按 / 字符串校验，绝不过本地路径机。"""
    raw = (workdir or "").replace("\\", "/")
    if ".." in raw.split("/"):
        raise ValueError("workdir 不允许包含 .. 路径段")
    if not raw.startswith("/") or len(raw) < 2:
        raise ValueError("workdir 必须为以 / 开头的 POSIX 绝对路径")
    if any(ch.isspace() for ch in raw):
        raise ValueError("workdir 不得含空白（渲染产物是 shell 命令行文本）")
    return posixpath.normpath(raw)


def _check_python(python):
    python = (python or "").replace("\\", "/")
    if not python.startswith("/") or ".." in python.split("/"):
        raise ValueError("python 必须为以 / 开头且不含 .. 的 POSIX 绝对路径")
    if any(ch.isspace() for ch in python):
        raise ValueError("python 不得含空白（渲染产物是 shell 命令行文本）")
    return python


def _check_port(port):
    if isinstance(port, bool) or not isinstance(port, int) \
            or not 1 <= port <= 65535:
        raise ValueError("port 必须为 1-65535 的整数")
    return port


def _vt_number(vt):
    """归一 VT 形参："VT1" → 1；内核控制台编号上限 63。"""
    text = (vt or "").strip().upper()
    suffix = text[2:] if text.startswith("VT") else ""
    if not suffix.isdigit() or not 1 <= int(suffix) <= 63:
        raise ValueError('vt 必须形如 "VT1"（前缀 VT + 1-63 的整数）')
    return int(suffix)


def _check_tty(tty):
    tty = (tty or "").strip()
    if not tty or "/" in tty or "%" in tty \
            or any(ch.isspace() for ch in tty):
        raise ValueError("tty 必须为不含空白、/ 与 % 的 systemd tty 名（如 tty1）")
    return tty


def _resolve_python(workdir, python):
    """python 缺省取 workdir/.venv/bin/python（install.sh 的 venv 布局）。"""
    if python is None:
        return posixpath.join(workdir, ".venv", "bin", "python")
    return _check_python(python)


def _desktop_command(python, workdir, port):
    """产品桌面命令行；scam.linux_desktop 由产品线自身提供，此处只渲染字符串。"""
    return (f"{python} -m scam.linux_desktop"
            f" --root {workdir} --host {DESKTOP_HOST} --port {port}")


def render_cage_session(*, user, workdir, python=None, port=8600, vt="VT1"):
    """渲染 cage 会话启动脚本（POSIX sh，主选）。

    cage 是 Wayland kiosk 合成器，只接受命令行式会话：合成器作为前台进程，
    产品桌面是其唯一全屏客户，客户退出即会话退出。cage 自身没有“选 VT”
    参数，VT 绑定来自启动上下文——真机由 systemd-logind seat 上指定 VT 的
    登录会话（配合 render_autologin_dropin）拉起本脚本，脚本只以注释声明
    该绑定，不假装能自己选 VT。
    """
    user = _check_user(user)
    workdir = _check_workdir(workdir)
    python = _resolve_python(workdir, python)
    port = _check_port(port)
    number = _vt_number(vt)
    vt = f"VT{number}"
    tty = f"tty{number}"
    return "\n".join([
        "#!/bin/sh",
        ENVIRONMENT_BANNER,
        f"# 主选会话：cage（Wayland kiosk 合成器）在 {vt}（/dev/{tty}）上运行，",
        "# 产品桌面 scam.linux_desktop 是其唯一全屏命令行式客户，客户退出即",
        "# 会话退出（合成器随客户结束）。",
        "# cage 没有“选 VT”参数：VT 绑定来自启动上下文——真机由 systemd-logind",
        f"# seat 上 {tty} 的登录会话（见 render_autologin_dropin）拉起本脚本。",
        f"# 会话用户：{user}（由登录上下文提供；脚本内不切换用户）。",
        "set -eu",
        "export XDG_SESSION_TYPE=wayland",
        "export QT_QPA_PLATFORM=wayland",
        f"cd {workdir}",
        f"exec cage -- {_desktop_command(python, workdir, port)}",
        "",
    ])


def render_weston_session(*, user, workdir, python=None, port=8600):
    """渲染 weston kiosk-shell 备选会话脚本（POSIX sh）。

    weston 不像 cage 那样用命令行参数直接拉起客户：脚本固定套接字名，后台
    起 kiosk-shell 合成器，有界等待（10 秒）其 Wayland 套接字就绪，再前台
    拉起产品桌面；桌面退出（含失败）都回收合成器并以桌面退出码退出。
    kiosk-shell 按 app-id 把客户端全屏铺排。
    """
    user = _check_user(user)
    workdir = _check_workdir(workdir)
    python = _resolve_python(workdir, python)
    port = _check_port(port)
    return "\n".join([
        "#!/bin/sh",
        ENVIRONMENT_BANNER,
        "# 备选会话：weston kiosk-shell（cage 不可用时的等价路径）——kiosk-shell",
        "# 按 app-id 把客户端全屏铺排。weston 不接受命令行式客户参数，脚本先",
        "# 固定套接字名后台起合成器，有界等待套接字就绪，再前台拉起产品桌面，",
        "# 桌面退出（含失败）都回收合成器并以桌面退出码退出。",
        f"# 会话用户：{user}（由登录上下文提供；脚本内不切换用户）。",
        "set -eu",
        "export XDG_SESSION_TYPE=wayland",
        "export QT_QPA_PLATFORM=wayland",
        ': "${XDG_RUNTIME_DIR:=/run/user/$(id -u)}"',
        "export XDG_RUNTIME_DIR WAYLAND_DISPLAY=wayland-0",
        "weston --shell=kiosk-shell.so --socket=wayland-0 &",
        "WESTON_PID=$!",
        'SOCKET="${XDG_RUNTIME_DIR}/wayland-0"',
        "i=0",
        'while [ ! -S "$SOCKET" ] && [ "$i" -lt 10 ]; do',
        "    sleep 1",
        "    i=$((i + 1))",
        "done",
        'if [ ! -S "$SOCKET" ]; then',
        '    kill "$WESTON_PID" 2>/dev/null || true',
        '    wait "$WESTON_PID" 2>/dev/null || true',
        '    echo "weston kiosk-shell 会话套接字 10s 未就绪" >&2',
        "    exit 1",
        "fi",
        "STATUS=0",
        f"{_desktop_command(python, workdir, port)} || STATUS=$?",
        'kill "$WESTON_PID" 2>/dev/null || true',
        'wait "$WESTON_PID" 2>/dev/null || true',
        'exit "$STATUS"',
        "",
    ])


def render_autologin_dropin(*, user, tty="tty1"):
    """渲染 getty 自动登录 drop-in（systemd-logind 真机专用模板）。

    覆盖 ExecStart 让 agetty 以 -a 在指定 tty 自动登录会话用户；配合 cage
    会话脚本即可「开机直进产品桌面」。落盘路径惯例为
    /etc/systemd/system/getty@tty1.service.d/autologin.conf，由真机装机流程
    写入，本渲染器只输出文本。%I 是 getty@ 模板单元的实例 specifier，$TERM
    由 systemd 以单元环境展开——两者都按 systemd 原样保留。
    """
    user = _check_user(user)
    tty = _check_tty(tty)
    return "\n".join([
        f"# /etc/systemd/system/getty@{tty}.service.d/autologin.conf",
        ENVIRONMENT_BANNER,
        f"# 仅适用于 systemd-logind 真机：覆盖 getty@{tty} 的 ExecStart，在该 tty 上",
        f"# 以 -a 自动登录会话用户 {user}；容器/无 logind 开发机不适用。",
        "[Service]",
        "ExecStart=",
        f"ExecStart=-/sbin/agetty -a {user} --noclear %I $TERM",
        "",
    ])


def render_seatd_note():
    """渲染无 systemd 机器的 seatd 备注文本（纯文本，不执行）。

    真机 seat 由 systemd-logind 管；无 systemd 的整机需以 seatd 代管 seat
    并把会话用户加入 seat 组。命令仅作示意，本渲染器不执行任何命令，也不
    提供安装步骤——软件包由整机镜像/装机流程负责。
    """
    return "\n".join([
        ENVIRONMENT_BANNER,
        "seatd 备注（无 systemd 机器专用）",
        "",
        "真机 seat 默认由 systemd-logind 管理；若目标整机没有 systemd，合成器",
        "（cage / weston kiosk-shell）将拿不到 seat 与输入设备，需改由 seatd 代管：",
        "",
        "  1. 由整机镜像/装机流程提供 seatd（本渲染器不安装任何软件包）；",
        "  2. 把会话用户加入 seat 组（命令示意，真机以 root 执行）：",
        "",
        "     sudo usermod -aG seat <user>",
        "     # 等价写法： sudo gpasswd -a <user> seat",
        "",
        "  3. 会话改经 seatd 在真实 VT 上启动 cage（命令行式会话）或 weston；",
        "     seat 接管、输入设备与开机链行为仍需无桌面真机验证。",
        "",
    ])


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="渲染无桌面机「开机直进产品桌面」会话模板（只输出 stdout）")
    ap.add_argument("--user", default=None,
                    help="会话用户（缺省当前用户；禁止模板占位符）")
    ap.add_argument("--workdir", default="/opt/scam", help="部署目录绝对路径")
    ap.add_argument("--python", default=None,
                    help="解释器绝对路径（缺省 workdir/.venv/bin/python）")
    ap.add_argument("--port", type=int, default=8600, help="产品桌面回环端口")
    ap.add_argument("--vt", default="VT1", help='cage 会话声明的 VT（如 "VT1"）')
    ap.add_argument("--tty", default="tty1", help="自动登录 drop-in 的 tty 名")
    args = ap.parse_args(argv)
    user = args.user or os.environ.get("USER") or getpass.getuser()
    try:
        sections = (
            ("cage 会话启动脚本（主选）",
             render_cage_session(user=user, workdir=args.workdir,
                                 python=args.python, port=args.port,
                                 vt=args.vt)),
            ("weston kiosk-shell 会话脚本（备选）",
             render_weston_session(user=user, workdir=args.workdir,
                                   python=args.python, port=args.port)),
            (f"getty@{args.tty} 自动登录 drop-in（systemd-logind 真机）",
             render_autologin_dropin(user=user, tty=args.tty)),
            ("seatd 备注（无 systemd 机器）", render_seatd_note()),
        )
    except ValueError as e:
        print(f"[desktop-session] {e}", file=sys.stderr)
        return 2
    for title, text in sections:
        print(f"### {title}")
        sys.stdout.write(text)
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
