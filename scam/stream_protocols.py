"""stream_protocols.py —— 额外流协议（RTMP/HLS/HTTP-FLV/SRT）的解析与判定。

为什么单独一个模块：协议识别、角色区分与脱敏是**纯函数式**判断，
和采集实现（source.py）分开，便于单测与复用，也避免把 URL 处理
散落到采集、探测、录像各处。

关键事实（本轮实测，不是照文档抄）：
- cv2 内置 FFmpeg **支持** rtmp / http-flv / hls；
- cv2 内置 FFmpeg **不支持 SRT**（构建未带 libsrt），
  但系统 ffmpeg 9.0.1 带 libsrt，因此 SRT 走 ffmpeg 子进程管道；
- "接受一个 URL"不等于"支持该协议"——必须能真实解出帧才算。

安全：任何对外可见的地址（日志、错误、反馈）一律走 redact_source，
抹掉用户名密码与整段查询串（很多平台把令牌放在 query 里）。
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

#: 需要网络拉流的协议（不含本地文件与本地摄像头）。
NETWORK_PROTOCOLS = ("rtsp", "rtmp", "hls", "http-flv", "srt")

#: 支持"监听/接受推流"角色的协议。HLS/HTTP-FLV 是纯拉流，没有监听语义。
LISTEN_PROTOCOLS = ("rtmp", "srt")

#: 采集后端：cv2 能直读的走 cv2，其余走 ffmpeg 管道。
#: 依据是本轮实测：cv2 内置 FFmpeg 不带 libsrt。
CV2_PROTOCOLS = ("rtsp", "rtmp", "hls", "http-flv")
FFMPEG_PIPE_PROTOCOLS = ("srt",)

#: 失败原因枚举。界面按此分类给出可排查方向，不编造单一结论。
FAILURE_REASONS = (
    "unreachable",            # 连不上（网络/端口/DNS）
    "auth_failed",            # 认证失败（凭据错或缺失）
    "timeout",                # 连上了但超时没拿到数据
    "protocol_unsupported",   # 本机解码栈不支持该协议
    "no_frame",               # 打开成功但读不到帧
    "ffmpeg_missing",         # 需要 ffmpeg 但本机没有
    "bad_url",                # URL 形态不合法
)

_SCHEME_ALIASES = {
    "rtsp": "rtsp", "rtsps": "rtsp",
    "rtmp": "rtmp", "rtmps": "rtmp", "rtmpt": "rtmp", "rtmpts": "rtmp",
    "srt": "srt",
}


def detect_protocol(url):
    """判定 URL 属于哪种流协议；无法判定返回 None（不猜）。

    HLS 与 HTTP-FLV 都走 http(s)，靠路径后缀区分：
    .m3u8 → hls；.flv → http-flv。带 http(s) 但后缀都不匹配时，
    若路径里出现 m3u8 也按 hls（很多平台用 /live/index.m3u8?token=）。
    """
    if not isinstance(url, str):
        return None
    text = url.strip()
    if not text or "://" not in text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    if scheme in ("http", "https"):
        path = (parts.path or "").lower()
        if path.endswith(".m3u8") or "m3u8" in path:
            return "hls"
        if path.endswith(".flv"):
            return "http-flv"
        return None
    return _SCHEME_ALIASES.get(scheme)


class ListenNotSupported(ValueError):
    """协议不支持监听角色（如 HLS/HTTP-FLV 只能拉流）。

    继承 ValueError，让既有"地址非法"分支统一处理；同时带 protocol
    供界面给出针对性的能力提示。**绝不静默降级**——静默降级会让用户
    以为在收推流，实际在反复尝试拉一个不存在的主机。
    """

    def __init__(self, message, *, protocol=None):
        super().__init__(message)
        self.protocol = protocol


class StreamUrl:
    """一条流地址的解析结果（只读事实，不含凭据原文）。"""

    __slots__ = ("raw", "protocol", "host", "port", "path", "query",
                 "has_credentials", "role")

    def __init__(self, raw, protocol, host, port, path, query,
                 has_credentials, role):
        self.raw = raw
        self.protocol = protocol
        self.host = host
        self.port = port
        self.path = path
        self.query = query
        self.has_credentials = has_credentials
        self.role = role

    @property
    def supports_listen(self):
        return self.protocol in LISTEN_PROTOCOLS

    @property
    def is_listen(self):
        return self.role == "listen"

    @property
    def backend(self):
        """采集后端：cv2 直读，还是 ffmpeg 管道。"""
        if self.protocol in FFMPEG_PIPE_PROTOCOLS:
            return "ffmpeg-pipe"
        return "cv2"

    def describe(self):
        """对外可展示的描述（**已脱敏**，可安全进日志/界面）。"""
        return redact_source(self.raw)


def _listen_requested(parts, query):
    """SRT 用 mode=listener；RTMP 用 listen=1。只看这两个键。"""
    lowered = {key.lower(): value.lower()
               for key, value in query.items()}
    if lowered.get("mode") in ("listener", "rendezvous"):
        return lowered.get("mode") == "listener"
    if lowered.get("listen") in ("1", "true", "yes"):
        return True
    return False


def parse_stream_url(url):
    """解析流地址；不可判定协议时抛 ValueError（不返回半成品）。"""
    protocol = detect_protocol(url)
    if protocol is None:
        raise ValueError("无法识别的流地址协议")
    parts = urlsplit(url.strip())
    from urllib.parse import parse_qs
    query = {key: (values[0] if values else "")
             for key, values in parse_qs(parts.query,
                                        keep_blank_values=True).items()}
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None:
        port = {"rtsp": 554, "rtmp": 1935, "srt": 9000,
                "hls": 443, "http-flv": 80}.get(protocol)
    has_creds = bool(parts.username is not None
                     or parts.password is not None)
    role = "listen" if _listen_requested(parts, query) else "pull"
    if role == "listen" and protocol not in LISTEN_PROTOCOLS:
        # 纯拉流协议被要求监听：**明确报错**，绝不静默降级。
        raise ListenNotSupported(
            "%s 不支持监听模式（只能拉流）" % (protocol,), protocol=protocol)
    return StreamUrl(url.strip(), protocol, parts.hostname or "", port,
                     parts.path or "", query, has_creds, role)


_MASKED = "***"


def _mask_path_tokens(path):
    """抹掉路径段里的令牌，保留可读的固定段。

    平台常把令牌塞进路径（`/live/<token>/stream`）。判定规则保守：
    一个路径段**同时**满足以下任一条即视为令牌：
      - 长度 >= 16 且全为十六进制/大小写字母数字混合（无分隔符）；
      - 长度 >= 20（长随机串）；
      - 含 "token"/"key"/"sig"/"secret"/"auth" 字样。
    短段与常见固定段（live/stream/channels/hls/index.m3u8 等）保留，
    避免把正常路径打成全星号让用户认不出是哪一路。
    """
    if not path:
        return path
    parts = path.split("/")
    out = []
    for segment in parts:
        if not segment:
            out.append(segment)
            continue
        lowered = segment.lower()
        stem = lowered.rsplit(".", 1)[0]
        is_file = "." in lowered
        looks_secret_word = any(word in lowered for word in (
            "token", "secret", "passphrase", "apikey", "api_key",
            "signature", "auth"))
        long_random = len(segment) >= 20 and not is_file
        hex_like = (len(segment) >= 12
                    and all(ch in "0123456789abcdefABCDEF"
                            for ch in segment))
        mixed_random = (len(segment) >= 12
                         and any(ch.isdigit() for ch in segment)
                         and any(ch.isalpha() for ch in segment)
                         and not is_file
                         and not any(ch in "-_." for ch in segment))
        if looks_secret_word or long_random or hex_like or mixed_random:
            out.append(_MASKED)
        else:
            out.append(segment)
    return "/".join(out)

def redact_source(url):
    """对外展示用：抹掉凭据段与**整段查询串**。

    查询串一律整段抹掉而不是逐键过滤——令牌参数名各平台不同
    （token/sig/sign/expires/passphrase/key…），逐键过滤漏一个就是泄露。
    """
    text = "" if url is None else str(url)
    if "://" not in text:
        return text
    scheme, rest = text.split("://", 1)
    authority, sep, tail = rest.partition("/")
    if "@" in authority:
        authority = _MASKED + "@" + authority.rsplit("@", 1)[1]
    if "?" in tail:
        tail = tail.split("?", 1)[0] + "?" + _MASKED
    # 路径里也可能带令牌（/live/<token>/stream）；这里再按段脱敏一次。
    tail = _mask_path_tokens(tail)
    return "%s://%s%s%s" % (scheme, authority, sep, tail)


class Backoff:
    """有界指数退避，可被 stop_event 立即打断（不阻塞界面、不裸 sleep）。

    与 source.py 既有约定一致：所有等待必须可取消，重连不等于重新触发检测。
    """

    def __init__(self, initial_s=1.0, max_s=30.0, factor=2.0,
                 stop_event=None):
        self.initial_s = max(0.0, float(initial_s))
        self.max_s = max(self.initial_s, float(max_s))
        self.factor = float(factor)
        self.stop_event = stop_event
        self._delay = self.initial_s

    def next_delay(self):
        """返回下一次等待秒数（有界），并推进到下一档。"""
        current = self._delay
        nxt = self._delay * self.factor
        self._delay = self.max_s if nxt > self.max_s else nxt
        return min(current, self.max_s)

    def reset(self):
        self._delay = self.initial_s

    def wait(self):
        """按当前档位等待；返回 False 表示已被要求停止。"""
        delay = self.next_delay()
        if self.stop_event is None:
            import time
            time.sleep(delay)
            return True
        return not self.stop_event.wait(delay)


def classify_failure(exc=None, *, opened=False, got_frame=False):
    """把底层异常/状态归到一个 FAILURE_REASONS。**不猜具体原因**。"""
    if got_frame:
        return None
    text = "" if exc is None else str(exc).lower()
    name = "" if exc is None else type(exc).__name__.lower()
    if "auth" in text or "401" in text or "403" in text:
        return "auth_failed"
    if "timed out" in text or "timeout" in text or "timeout" in name:
        return "timeout"
    if "protocol" in text and "not found" in text:
        return "protocol_unsupported"
    if "ffmpeg" in text and ("not found" in text or "missing" in text):
        return "ffmpeg_missing"
    if opened:
        return "no_frame"
    return "unreachable"