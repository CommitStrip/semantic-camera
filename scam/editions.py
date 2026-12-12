"""产品档案：语义摄像头（Windows 11 值守工作站）。

本仓库只发行一个产品版本；入口、默认值、数据落点与验收都在这里集中声明，
禁止在业务模块里散落平台判断。
"""

from dataclasses import dataclass
import os
import sys

from .platform import app_data_dir


@dataclass(frozen=True)
class Edition:
    key: str
    display_name: str
    platform: str
    default_host: str = "127.0.0.1"
    default_port: int = 8600

    def default_db(self):
        return os.path.join(app_data_dir(), "storage", "scam.db")

    def default_config(self):
        """产品默认配置路径；程序自己决定落点，不要求安装目录可写。"""
        return os.path.join(app_data_dir(), "cameras.json")


WIN11_WORKSTATION = Edition(
    key="win11",
    display_name="语义摄像头 Win11 值守工作站版",
    platform="win32",
)

MACOS_WORKSTATION = Edition(
    key="macos",
    display_name="语义摄像头 macOS 值守工作站版",
    platform="darwin",
)

EDITIONS = {
    WIN11_WORKSTATION.key: WIN11_WORKSTATION,
    MACOS_WORKSTATION.key: MACOS_WORKSTATION,
}

DEFAULT_EDITION = WIN11_WORKSTATION


def current_edition(current=None):
    """按运行平台返回对应的产品版本档案。"""
    current = current or sys.platform
    if current == "darwin":
        return MACOS_WORKSTATION
    return WIN11_WORKSTATION


def get_edition(key=None):
    """解析版本档案；未指定时返回默认产品版本。"""
    if key is None:
        return DEFAULT_EDITION
    try:
        return EDITIONS[key]
    except KeyError as exc:
        raise ValueError(f"未知产品版本: {key}") from exc


def platform_error(edition, current=None):
    """返回平台不匹配错误；匹配时返回 None，便于入口和测试共用。"""
    current = current or sys.platform
    if edition.platform == "win32" and current != "win32":
        return "Win11 版只能在 Windows 11 上启动"
    if edition.platform == "darwin" and current != "darwin":
        return "macOS 版只能在 macOS 上启动"
    return None
