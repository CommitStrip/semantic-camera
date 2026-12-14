"""macos_app_entry.py —— macOS 发行包后端顶层入口（PyInstaller 打包用）。"""

import sys

from scam.editions import MACOS_WORKSTATION
from scam.macos import main
from scam.win11_config_check import main as config_check_main


def _desktop(argv):
    """桌面模式：由 macOS 原生 WKWebView 外壳经 stdio JSONL v1 协议驱动。"""
    from scam.win11_desktop import desktop_main
    return desktop_main(argv, edition=MACOS_WORKSTATION.key)


if __name__ == "__main__":
    _argv = sys.argv[1:]
    if "--check-config" in _argv:
        if "--desktop" in _argv:
            sys.exit(2)
        sys.exit(config_check_main([a for a in _argv if a != "--check-config"]))
    if "--desktop" in _argv:
        sys.exit(_desktop([a for a in _argv if a != "--desktop"]))
    sys.exit(main(_argv))
