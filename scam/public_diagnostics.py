"""public_diagnostics.py —— 公开诊断脱敏（本机显示 vs 对外分享分开）。

为什么要分开：
- 本机界面需要显示本地路径，用户才能认出"这是哪台机器上的哪份配置"；
- 公开诊断 / 导出报告 / 社区反馈会贴到 issue 或群里，默认必须脱敏。

"不是密码"不等于"可以公开"：绝对路径会暴露用户名与目录结构，
URL 查询串可能带签名令牌，路径段也可能带令牌。

实现原则：复用 stream_protocols.redact_source，不另建第三套脱敏实现。
保留可诊断的信息：协议、错误类别、不敏感来源标识（如相机 id）。
"""

from __future__ import annotations

import os
import re

#: 可能承载路径的键名（命中即脱敏）。
PATH_KEYS = frozenset({
    "path", "file", "file_path", "event_db", "db_path", "baseline_db",
    "storage_root", "config_path", "model_path", "model_dir",
    "evidence_root", "data_dir", "install_root", "asset_root",
    "repo_path", "log_path", "screenshot", "screenshot_dir",
})

#: 可能承载 URL 的键名。
URL_KEYS = frozenset({"source", "url", "webhook", "base_url", "endpoint",
                      "source_url", "rtsp_url", "masked"})


def redact_path(value):
    """绝对路径 -> 只保留最后两级；相对路径原样保留。

    为什么保留最后两级：用户与社区都需要"是哪个文件"来定位问题，
    但完整路径会暴露用户名。例如：
      C:/Users/alice/AppData/Local/scam/events.db -> .../scam/events.db
    """
    text = "" if value is None else str(value)
    if not text:
        return text
    looks_absolute = (os.path.isabs(text) or text.startswith("~")
                      or re.match(r"^[A-Za-z]:[\\/]", text) is not None
                      or text.startswith("\\\\"))
    if not looks_absolute:
        return text
    parts = [segment for segment in re.split(r"[\\/]+", text) if segment]
    if not parts:
        return "...";
    tail = parts[-2:] if len(parts) >= 2 else parts[-1:]
    return ".../" + "/".join(tail)


def _redact_value(key, value):
    """按键名判定类型；**其余字符串也兜底扫一遍**。

    为什么不能只按键名：错误信息、note、日志片段这类自由文本里同样会
    嵌进路径与 URL（实测 `note` 字段直接带出 /home/<user>/...）。
    键名命中走精确脱敏，未命中的字符串走 redact_text 兜底。
    """
    lowered = str(key or "").lower()
    if isinstance(value, str):
        # URL 判定**优先于**键名：任何字段里出现 :// 都按 URL 脱敏，
        # 否则 config_path 之类字段里塞了 URL 会漏掉查询串令牌。
        if "://" in value:
            from .stream_protocols import redact_source
            return redact_source(value)
        if lowered in PATH_KEYS:
            return redact_path(value)
        return redact_text(value)
    return value


def redact_payload(payload, *, _depth=0):
    """递归脱敏：按**键名**判定该值是路径还是 URL，其余原样保留。
    只改路径/URL 类字段，不动相机 id、错误码、计数这些诊断需要的东西。
    """
    if _depth > 8:
        return payload
    if isinstance(payload, dict):
        out = {}
        for key, value in payload.items():
            if isinstance(value, (dict, list, tuple)):
                out[key] = redact_payload(value, _depth=_depth + 1)
            else:
                out[key] = _redact_value(key, value)
        return out
    if isinstance(payload, (list, tuple)):
        return [redact_payload(item, _depth=_depth + 1) for item in payload]
    return payload


def redact_text(text):
    """在自由文本里兜底抹掉高置信敏感形态（导出报告/日志片段用）。

    只处理三类：URL（含凭据与查询串）、Windows 绝对路径、POSIX 绝对路径。
    不做过度替换——把正常内容打马赛克会让诊断失去价值。
    """
    body = "" if text is None else str(text)
    if not body:
        return body
    from .stream_protocols import redact_source

    def _url(match):
        return redact_source(match.group(0))

    # 用显式字符类，避免引号拼接：URL 以空白或尖括号结束。
    body = re.sub(r"[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s<>\x22\x27]+", _url, body)
    body = re.sub(r"[A-Za-z]:\\[^\s<>|\x22\x27]+",
                   lambda m: redact_path(m.group(0)), body)
    body = re.sub(r"(?<![\w])/(?:home|Users|root|opt|var)/[^\s<>\x22\x27]+",
                   lambda m: redact_path(m.group(0)), body)
    return body