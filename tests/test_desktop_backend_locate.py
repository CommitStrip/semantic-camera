# -*- coding: utf-8 -*-
"""桌面壳后端定位合同：壳必须按自身所在目录定位内部后端，
不得写死生产安装路径；单实例通道与唤起事件跟随实际安装根；
环境变量覆盖仅在非空白时生效（空值绝不回退成相对路径）；
后端缺失时的用户提示必须写出实际查找路径。

本测试解析 C# 源码文本断言合同（不编译、不启动、不安装）。
行为级验证由临时探针工程承担（真实编译执行五种环境条件）。
编译验证由构建流程承担。
"""
import re
from pathlib import Path

_DESKTOP = Path(__file__).resolve().parents[1] / "desktop" / "win11"
_SESSION = _DESKTOP / "BackendSession.cs"
_PROGRAM = _DESKTOP / "Program.cs"
_WINDOW = _DESKTOP / "MainWindow.cs"


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _member_body(source: str, signature: str) -> str:
    """截取从成员签名到下一个同级成员为止的文本（表达式/块体均适用）。"""
    start = source.index(signature)
    nxt = source.find("\n    public static", start + 1)
    return source[start:nxt if nxt >= 0 else len(source)]


def _install_dir_member() -> str:
    body = _member_body(_source(_SESSION), "public static string InstallDir")
    assert body, "BackendSession.InstallDir 成员必须在场"
    return body


def test_install_dir_defaults_to_own_directory():
    """默认安装根必须是壳自身所在目录（AppContext.BaseDirectory），
    不得默认指向固定生产安装路径。"""
    body = _install_dir_member()
    assert "AppContext.BaseDirectory" in body, \
        "InstallDir 默认值须为 AppContext.BaseDirectory（按自身目录定位）"
    assert "Programs" not in body, \
        "InstallDir 不得写死 Programs\\SemanticCamera 生产路径"
    assert "SpecialFolder" not in body, \
        "InstallDir 不得基于用户目录推导安装根"


def test_install_dir_env_override_kept():
    """SEMANTIC_CAMERA_INSTALL_DIR 显式覆盖必须保留。"""
    assert "SEMANTIC_CAMERA_INSTALL_DIR" in _install_dir_member()


def test_blank_env_override_treated_as_unset():
    """空/空白覆盖视同未设置：不得产出相对路径或垃圾路径。"""
    for signature in ("public static string InstallDir",
                      "public static string BackendExePath"):
        body = _member_body(_source(_SESSION), signature)
        assert "IsNullOrWhiteSpace" in body, \
            f"{signature} 须忽略空/空白覆盖（IsNullOrWhiteSpace 守卫）"


def test_backend_exe_path_still_relative_to_install_dir():
    """后端可执行文件路径仍由 InstallDir + backend 子目录组合而来。"""
    body = _member_body(_source(_SESSION),
                        "public static string BackendExePath")
    assert "SEMANTIC_CAMERA_BACKEND" in body, "后端路径显式覆盖须保留"
    assert "InstallDir" in body, "后端路径须相对 InstallDir 组合"


def test_ipc_channel_follows_install_dir():
    """单实例互斥通道与唤起事件名必须从 BackendSession.InstallDir 派生，
    保证不同安装目录（如测试安装）互不唤起、不误连正式版。"""
    body = _source(_PROGRAM)
    match = re.search(r"internal static string IpcChannelName\(\)(.*?)\n    \}",
                      body, re.S)
    assert match, "Program.IpcChannelName 必须在场"
    assert "BackendSession.InstallDir" in match.group(1), \
        "IPC 通道名须由实际安装根派生"


def test_startup_failure_message_shows_searched_path():
    """首次启动失败提示必须包含实际查找的后端路径。"""
    src = _source(_PROGRAM)
    match = re.search(r"catch \(Exception ex\)(.*?)app\.Run\(\);", src, re.S)
    assert match, "Program.Main 的启动异常处理必须在场"
    assert "BackendExePath" in match.group(1), \
        "启动失败提示须引用 BackendSession.BackendExePath 展示实际查找路径"


def test_restart_failure_message_shows_searched_path():
    """托盘「重新启动后台」失败提示必须包含实际查找的后端路径。"""
    src = _source(_WINDOW)
    index = src.find("后台重启失败")
    assert index >= 0, "托盘重启失败提示必须在场"
    assert "BackendExePath" in src[index:index + 500], \
        "重启失败提示须引用 BackendSession.BackendExePath 展示实际查找路径"
