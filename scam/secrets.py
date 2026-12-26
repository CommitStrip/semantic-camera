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
Windows 密钥使用当前用户 DPAPI 加密；同一用户权限下的进程仍可解密。
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import json
import os
import re
import stat
from pathlib import Path

#: 引用名允许的字符：字母数字与 --_. ，避免路径穿越与注入。
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

#: 密钥值长度上限（防止把整段文件粘进来）。
_MAX_LEN = 4096

#: Windows DPAPI 密文前缀（区分已加密条目与旧版明文条目）。
_DPAPI_PREFIX = "dpapi:"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_encrypt(plaintext: str) -> str:
    """使用 Windows DPAPI 加密当前用户密钥，返回 `dpapi:<base64>`。"""
    raw = plaintext.encode("utf-8")
    if os.name != "nt" or not hasattr(ctypes, "windll"):
        raise OSError('Windows DPAPI unavailable')
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_wchar_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = ctypes.wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(raw, len(raw))
    blob_in = _DataBlob(len(raw), buf)
    blob_out = _DataBlob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        "semantic-camera-secret",
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        raise OSError("DPAPI CryptProtectData failed")
    try:
        cipher = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))
    return _DPAPI_PREFIX + base64.b64encode(cipher).decode("ascii")


def _dpapi_decrypt(token: str) -> str | None:
    """解密 `dpapi:<base64>` 密文；解密失败返回 None。"""
    if not isinstance(token, str) or not token.startswith(_DPAPI_PREFIX):
        return None
    try:
        cipher = base64.b64decode(token[len(_DPAPI_PREFIX):], validate=True)
    except Exception:  # noqa: BLE001
        return None
    if not cipher:
        return None
    if os.name != "nt" or not hasattr(ctypes, "windll"):
        return None
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = ctypes.wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    buf = ctypes.create_string_buffer(cipher, len(cipher))
    blob_in = _DataBlob(len(cipher), buf)
    blob_out = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        None,
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        return None
    try:
        raw = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def validate_ref(name):
    """校验引用名；非法返回 False。"""
    return isinstance(name, str) and bool(_NAME_RE.fullmatch(name))


def _secrets_dir():
    """本机应用数据目录下的密钥目录；跟随系统的应用数据位置。"""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if base:
        return Path(base) / "semantic-camera"
    from .platform import app_data_dir
    return Path(app_data_dir())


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
    migrated = False
    for key, val in raw.items():
        if not isinstance(key, str) or not isinstance(val, str) or not val:
            continue
        if val.startswith(_DPAPI_PREFIX):
            plain = _dpapi_decrypt(val)
            if plain:
                out[key] = plain
        else:
            out[key] = val
            migrated = True
    if migrated and out and os.name == 'nt':
        try:
            encrypted = dict(raw)
            for key, val in raw.items():
                if isinstance(val, str) and val and not val.startswith(_DPAPI_PREFIX):
                    encrypted[key] = _dpapi_encrypt(val)
            _write_encrypted(encrypted)
        except OSError:
            pass
    return out


def _save(data):
    """使用 Windows DPAPI 加密后原子写入，并尽量收紧权限。"""
    if os.name != 'nt':
        # Keep the existing fallback store behavior; never label base64 as DPAPI.
        return _write_encrypted(data)
    encrypted = {}
    # Keep unreadable ciphertext: another user's DPAPI data must not be erased.
    try:
        previous = json.loads(secrets_path().read_text(encoding='utf-8'))
        if isinstance(previous, dict):
            encrypted.update({k: v for k, v in previous.items()
                if isinstance(v, str) and v.startswith(_DPAPI_PREFIX)
                and _dpapi_decrypt(v) is None})
    except (OSError, ValueError):
        pass
    for key, val in data.items():
        if not isinstance(val, str) or not val:
            continue
        encrypted[key] = _dpapi_encrypt(val)
    _write_encrypted(encrypted)


def _write_encrypted(encrypted):
    from .platform import to_long_path, write_text_atomic
    path = secrets_path()
    text = json.dumps(encrypted, ensure_ascii=False, indent=2, sort_keys=True)
    write_text_atomic(path, text)
    try:
        # POSIX 下 0600；Windows 上 os.chmod 只影响只读位，
        # 真正的 ACL 收紧由系统默认的用户目录权限提供。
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
