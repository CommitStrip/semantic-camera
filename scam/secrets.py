"""secrets.py —— 本机密钥存储（不进场所档案、不出现在接口响应里）。

为什么需要：
云端通道的密钥此前只能通过**环境变量**提供，配置界面里只能填
"环境变量名"。普通用户既不知道什么是环境变量，也不知道怎么设置，
结果是"云端 API 明明是最快提升理解质量的方式，却几乎没人配得成功"。

设计约束（与既有合同一致）：
- 场所档案里**只允许出现密钥引用名**（如 `cloud-default`），
  绝不允许出现密钥字面值；`validate_l3_config` 的禁字面值规则保持不变。
- 密钥值存在本机独立文件里，与场所档案分离：
  场所档案可能被复制、备份、发给人看，密钥文件不该跟着走。
- 接口响应、日志、异常文本**绝不带出密钥值**。

诚实说明：
密钥以明文 JSON 落盘，仅靠文件权限（0600）保护；本机同权限进程仍可读取。
历史遗留的 DPAPI 密文条目（``dpapi:`` 前缀）在本机不可解密，
读取时一律按不可用**丢弃**，绝不当明文返回。
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path

#: 引用名允许的字符：字母数字与 --_. ，避免路径穿越与注入。
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

#: 密钥值长度上限（防止把整段文件粘进来）。
_MAX_LEN = 4096

#: 遗留 DPAPI 密文前缀。读到带前缀的条目视为不可用并丢弃，
#: 绝不解码为明文返回；写入侧也绝不把明文标注成该前缀。
_DPAPI_PREFIX = "dpapi:"


def validate_ref(name):
    """校验引用名；非法返回 False。"""
    return isinstance(name, str) and bool(_NAME_RE.fullmatch(name))


def _secrets_dir():
    """密钥目录：与已接受存储合同同根（events-v3.db / scam.db 同在 ./storage/）。

    绝不落用户家目录；相对路径由服务 WorkingDirectory 决定实际位置。
    """
    return Path("storage")


def secrets_path():
    """密钥文件路径。"""
    return _secrets_dir() / "secrets.json"


def _load():
    path = secrets_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # 文件损坏时按"没有密钥"处理：宁可让用户重填，也不静默用坏数据。
        return {}
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not isinstance(val, str) or not val:
            continue
        if val.startswith(_DPAPI_PREFIX):
            # 遗留 DPAPI 密文不可解密：按不可用丢弃，绝不当明文返回。
            continue
        out[key] = val
    return out


def _save(data):
    """原子写入密钥存储（由 _write_encrypted 落盘并收紧权限）。"""
    _write_encrypted(data)


def _write_encrypted(encrypted):
    from .platform import to_long_path, write_text_atomic
    path = secrets_path()
    text = json.dumps(encrypted, ensure_ascii=False, indent=2, sort_keys=True)
    write_text_atomic(path, text)
    try:
        # 0600：仅文件属主可读写。
        os.chmod(to_long_path(path), stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def set_secret(name, value):
    """写入或覆盖一个密钥；返回 True/False（不抛异常、不回显值）。"""
    if not validate_ref(name):
        return False
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value or len(value) > _MAX_LEN:
        return False
    # 控制字符一律拒绝：可能破坏 HTTP 头。
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    data = _load()
    data[name] = value
    try:
        _save(data)
    except OSError:
        return False
    return True


def get_secret(name):
    """读取密钥；不存在返回 None。**调用方不得把它写进日志或响应。**"""
    if not validate_ref(name):
        return None
    value = _load().get(name)
    return value if isinstance(value, str) and value else None


def has_secret(name):
    """是否已存在该密钥（只回布尔，不回值）。"""
    return get_secret(name) is not None


def delete_secret(name):
    """删除密钥；返回是否真的删掉了。"""
    if not validate_ref(name):
        return False
    data = _load()
    if name not in data:
        return False
    data.pop(name, None)
    try:
        _save(data)
    except OSError:
        return False
    return True


def list_secret_refs():
    """已配置的引用名列表（只回名字，绝不回值）。"""
    return sorted(k for k in _load() if validate_ref(k))


def mask(value):
    """把密钥渲染成可安全展示的形式：保留末 4 位，其余打码。"""
    if not isinstance(value, str) or not value:
        return ""
    tail = value[-4:] if len(value) >= 8 else ""
    return "********" + tail
