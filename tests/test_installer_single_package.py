"""安装包"只装一个就能用"的合同：随包 WebView2 + 壳自包含。

背景：此前安装器只**检测** .NET 8 与 WebView2 并给官网链接，等于把两个运行时
的安装推给用户。干净机器上"装了包却打不开"，这是交付缺口，不是使用说明问题。

本测试锁住三条不可退化的性质：
1. 安装器可以随包分发 WebView2 引导程序，并在安装期**静默安装**；
2. 传了引导程序路径但文件不存在时**编译期就失败**（不产出装完不能用的包）；
3. 构建文档要求壳**自包含发布**，并明确框架依赖发布的包不得对外分发。
"""

from __future__ import annotations

import pathlib

REPO = pathlib.Path(__file__).resolve().parents[1]
ISS = REPO / "packaging" / "windows" / "semantic-camera.iss"
WINDOWS_README = REPO / "packaging" / "windows" / "README.md"


def _iss() -> str:
    return ISS.read_text(encoding="utf-8")


def test_installer_can_bundle_and_silently_install_webview2():
    """随包分发引导程序 + 安装期静默安装（用户零操作）。"""
    text = _iss()
    assert "#define BundledWebView2" in text, "缺少随包 WebView2 的编译开关"
    assert "MicrosoftEdgeWebview2Setup.exe" in text, "引导程序未进安装器文件清单"
    assert 'DestDir: "{tmp}"' in text, "引导程序应解到临时目录（安装后不留）"
    assert "deleteafterinstall" in text, "引导程序应在安装后清理"
    assert "/silent /install" in text, "缺少官方静默安装参数"
    assert "AfterInstall: InstallBundledWebView2Now" in text, \
        "静默安装应挂在文件落地之后（{tmp} 中的文件此前尚不存在）"


def test_missing_bundled_runtime_fails_at_compile_time():
    """传了路径却不存在 → 编译期 #error，不产出装完不能用的包。"""
    text = _iss()
    assert "#error BundledWebView2" in text
    assert "FileExists(BundledWebView2) == 0" in text


def test_webview2_install_is_skipped_when_already_present():
    """已装 WebView2 的机器不应重复安装。"""
    text = _iss()
    proc = text.split("procedure InstallBundledWebView2Now", 1)[-1]
    assert "WebView2RuntimePresent() then Exit" in proc, \
        "已装运行时时应直接跳过，不重复安装"


def test_build_docs_require_self_contained_shell():
    """壳必须自包含发布；框架依赖包不得对外分发。"""
    readme = WINDOWS_README.read_text(encoding="utf-8")
    assert "--self-contained true" in readme, "缺少自包含发布参数"
    assert "-r win-x64" in readme, "缺少运行时标识符"
    assert "不得作为对外分发的包" in readme, \
        "必须写明框架依赖包不能对外分发（否则用户装完缺 .NET）"
    assert "/DBundledWebView2" in readme, "编译命令需含随包运行时参数"

def test_self_contained_shell_skips_dotnet_check():
    """.NET 检测必须按编译期开关跳过：自包含时运行时随包，不得再提示目标机装。"""
    text = _iss()
    assert "#define ShellSelfContained" in text, "缺少自包含编译开关"
    assert '#if ShellSelfContained == "0"' in text, \
        ".NET 检测必须按 ShellSelfContained 条件编译"
    # 检测语句必须在条件块内（不能无条件执行）
    block = text.split('#if ShellSelfContained == "0"', 1)[-1]
    assert "DotNetDesktopRuntime8Present()" in block.split("#endif", 1)[0], \
        ".NET 检测应在 ShellSelfContained==0 的分支里"


def test_silent_install_never_blocks_on_dialogs():
    """静默安装下不得弹框：实测 Inno 的 MsgBox 在 /VERYSILENT 下仍会阻塞。"""
    text = _iss()
    assert "function IsSilentInstall(): Boolean" in text
    assert "WizardSilent()" in text
    # 缺运行时提示与 WebView2 失败提示都必须受静默判定保护
    guarded = text.split("if missing = '' then Exit;", 1)[-1]
    assert "if IsSilentInstall() then Exit;" in guarded, \
        "缺运行时提示必须先判断静默，避免弹框卡死"
    proc = text.split("procedure InstallBundledWebView2Now", 1)[-1].split("end;", 5)[0]
    assert "(not IsSilentInstall())" in proc, \
        "WebView2 失败提示必须受静默判定保护"
