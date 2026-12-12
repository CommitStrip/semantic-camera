"""产品版本边界：Linux NVR。

检测、跟踪、裁决、存储等领域核心独立于入口与部署形态存在，
这里是版本档案的唯一真值，禁止在业务模块里散落平台判断。
"""

from dataclasses import dataclass
import os
import sys


@dataclass(frozen=True)
class Edition:
    key: str
    display_name: str
    platform: str
    default_host: str = "127.0.0.1"
    default_port: int = 8600

    def default_db(self):
        # Linux 服务由 systemd WorkingDirectory 决定数据落点。
        return os.path.join(".", "storage", "scam.db")

    def default_config(self):
        """产品默认配置路径。"""
        return "cameras.json"


LINUX_NVR = Edition(
    key="linux-nvr",
    display_name="语义摄像头 Linux NVR 版",
    platform="linux",
)

EDITIONS = {
    LINUX_NVR.key: LINUX_NVR,
}


def get_edition(key=None):
    """解析版本；入口未指定时返回 Linux NVR。"""
    if key is None:
        return LINUX_NVR
    try:
        return EDITIONS[key]
    except KeyError as exc:
        raise ValueError(f"未知产品版本: {key}") from exc


def platform_error(edition, current=None):
    """返回平台不匹配错误；匹配时返回 None，便于入口和测试共用。"""
    current = current or sys.platform
    if edition.platform == "linux" and not current.startswith("linux"):
        return "Linux NVR 版只能在 Linux 上启动"
    return None
