"""model_fetch.py —— 一条命令把模型拉到本机。

设计取向与常见做法一致（类似各家的 model pull）：

- 目标目录确定：<模型根>/<名字>，不散落在缓存里，便于 use 与删除。
- 可续传：下载中断后重跑会从断点继续，不从头再来。
- 依赖先查：缺 transformers/torch 时直接说清楚，而不是下完 2GB 才报错。
- 不静默失败：下载不全就报错，不写安装标记。

两类模型分开走：

- **单文件检测器**：用标准库 HTTP 直接下那一个文件，并用仓库里冻结的
  SHA-256 校验。不引入 huggingface_hub —— 少一个重依赖，少一类代理/
  证书问题，而且校验强度反而更高（比对的是内容哈希，不是仓库元数据）。
- **目录型 VLM**：交给 huggingface_hub 拉整套快照（它处理 LFS 与多文件）。
  Linux 上缓存目录默认收进模型根（models/hf-cache），不落 ~/.cache；
  显式设置的 HF 缓存环境变量优先。
"""

from __future__ import annotations

import hashlib
import os
import time
import urllib.error
import urllib.request

from . import model_registry

#: 单文件下载允许的托管域名族。CDN 主机名带地域前缀且会变，
#: 逐个枚举必然漏；真正的围栏是下载后比对的冻结 SHA-256。
_ALLOWED_HOSTS = ("huggingface.co", "hf.co")

#: 这些变量一旦显式设置，Hugging Face 缓存落点由调用方决定：
#: 不再注入 models_root() 下的默认缓存目录，避免改写用户指定的落点。
_HF_CACHE_ENV = ("HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE", "HF_HOME",
                 "XDG_CACHE_HOME")


def hf_cache_dir():
    """默认把 HF 缓存收进 models_root()/hf-cache，不落家目录。

    目录型 VLM 走 snapshot_download，不显式指定 cache_dir 时上游把缓存
    默认解析到 ~/.cache/huggingface，与"落点由 WorkingDirectory 决定"的
    部署合同冲突。这里在调用方未显式设置缓存环境变量时改用
    models_root()/hf-cache；任一覆盖变量已设置时返回 None，
    保持上游默认，不悄悄改掉用户显式指定的缓存位置。
    """
    if any(os.environ.get(var) for var in _HF_CACHE_ENV):
        return None
    return model_registry.models_root() / "hf-cache"


class FetchError(RuntimeError):
    """下载失败：消息面向用户，带可执行的下一步。"""


def _human(mb):
    return "%.1f MB" % (mb,) if mb is not None else "未知大小"


def _host_allowed(host):
    host = (host or "").lower().rstrip(".")
    if not host:
        return False
    return any(host == allowed or host.endswith("." + allowed)
               for allowed in _ALLOWED_HOSTS)


def _sha256_file(path, chunk=1 << 20):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def _download_single(name, item, target, *, force=False):
    """下单个模型文件：先下到临时名，校验哈希后再原子改名。

    哈希不符的下载物直接删除，绝不落位——半个模型比没有模型更难排查。
    """
    url = item.get("url")
    expected = item.get("sha256")
    if not url or not expected:
        raise FetchError("模型 %s 缺少下载地址或冻结哈希，拒绝下载" % (name,))
    parsed = urllib.request.urlparse(url)
    if parsed.scheme != "https":
        raise FetchError("只允许 HTTPS 下载源：%s" % (url,))
    if not _host_allowed(parsed.hostname):
        raise FetchError("下载源域名不在白名单：%s" % (parsed.hostname,))

    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(target.suffix + ".part")
    offset = 0
    if partial.is_file() and not force:
        # 续传：上一次下到一半。用 Range 从断点继续。
        offset = partial.stat().st_size
    else:
        partial.unlink(missing_ok=True)

    request = urllib.request.Request(url)
    if offset:
        request.add_header("Range", "bytes=%d-" % (offset,))
    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            mode = "ab" if offset and response.status == 206 else "wb"
            with open(partial, mode) as handle:
                while True:
                    block = response.read(1 << 20)
                    if not block:
                        break
                    handle.write(block)
    except urllib.error.HTTPError as exc:
        if not (exc.code == 416 and offset):
            raise FetchError("下载失败：HTTP %s；可重跑续传" % (exc.code,)) from exc
    except Exception as exc:  # noqa: BLE001 - 网络异常类型不稳定
        raise FetchError("下载失败：%s；可重跑续传" % (str(exc)[:160],)) from exc

    actual = _sha256_file(partial)
    if actual != expected.lower():
        partial.unlink(missing_ok=True)
        raise FetchError(
            "下载内容校验不符：期望 %s…，实测 %s…（已删除，不落位）"
            % (expected[:16], actual[:16]))
    os.replace(partial, target)
    return {"name": name, "path": str(target),
            "size_mb": model_registry.installed_size_mb(name),
            "seconds": round(time.time() - started, 1)}


def pull(name, *, revision=None, token=None, dry_run=False, force=False):
    """下载指定模型。返回摘要字典；失败抛 FetchError。

    force=True 时即使已安装也重跑下载，用于补齐缺失文件（例如上次过滤掉了
    trust_remote_code 需要的 .py）。
    """
    item = model_registry.entry(name)
    target = model_registry.install_dir(name)

    if model_registry.is_installed(name) and not revision and not force:
        # 单文件模型回报那个文件本身；回报目录会让调用方以为拿到了模型路径。
        actual = model_registry.model_file(name) or target
        return {"name": name, "path": str(actual), "skipped": "already",
                "size_mb": model_registry.installed_size_mb(name)}
    if dry_run:
        return {"name": name, "path": str(target), "dry_run": True,
                "repo": item.get("hf_repo"),
                "approx_size_mb": item.get("approx_size_mb")}

    missing = model_registry.missing_requirements(name)
    if missing:
        raise FetchError(
            "缺少依赖 %s：请先安装后再拉取模型（pip install %s）"
            % (", ".join(missing), " ".join(missing)))

    single = item.get("hf_file")
    if single:
        # 单文件模型的落位路径是"目录/文件名"，不是目录本身。
        result = _download_single(name, item,
                                  model_registry.model_file(name),
                                  force=force)
        model_registry.write_installed(name, {
            "name": name,
            "repo": item.get("hf_repo"),
            "file": single,
            "sha256": item.get("sha256"),
            "path": result["path"],
            "size_mb": result["size_mb"],
            "fetched_at": round(time.time(), 3),
            "seconds": result["seconds"],
        })
        return result

    repo = item.get("hf_repo")
    if not repo:
        raise FetchError("模型 %s 没有可下载来源" % (name,))

    try:
        from huggingface_hub import snapshot_download
    except ImportError as exc:  # pragma: no cover - 环境缺失分支
        raise FetchError("缺少 huggingface_hub：pip install huggingface_hub") from exc

    if os.environ.get("HF_HUB_OFFLINE") in ("1", "true", "True"):
        raise FetchError("当前处于离线模式（HF_HUB_OFFLINE=1），无法下载")

    target.mkdir(parents=True, exist_ok=True)
    started = time.time()
    cache_dir = hf_cache_dir()
    try:
        path = snapshot_download(
            repo_id=repo,
            revision=revision,
            local_dir=str(target),
            cache_dir=str(cache_dir) if cache_dir else None,
            token=token or os.environ.get("HF_TOKEN") or None,
            # 只排除明确的非部署内容。注意**不能**排除 *.py：
            # InternVL 这类模型靠 trust_remote_code 加载，缺 .py 会直接加载失败。
            ignore_patterns=("*.git*", "training/*", "*.pth", "*.h5", "*.msgpack"),
        )
    except Exception as exc:  # noqa: BLE001 - 上游异常类型不稳定
        raise FetchError("下载失败：%s；可重跑续传" % (str(exc)[:200],)) from exc

    size_mb = model_registry.installed_size_mb(name)
    if size_mb <= 0:
        raise FetchError("下载后目录为空：%s" % (target,))
    model_registry.write_installed(name, {
        "name": name,
        "repo": repo,
        "revision": revision,
        "path": str(path or target),
        "files": sorted(child.name for child in target.iterdir()),
        "size_mb": size_mb,
        "fetched_at": round(time.time(), 3),
        "seconds": round(time.time() - started, 1),
    })
    return {"name": name, "path": str(path or target), "size_mb": size_mb,
            "seconds": round(time.time() - started, 1)}


def check_source(name):
    """联网检查来源是否可达（不下载）；失败抛 FetchError。"""
    item = model_registry.entry(name)
    url = item.get("url")
    if url:
        request = urllib.request.Request(url, method="HEAD")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return {"name": name, "url": url,
                        "bytes": response.headers.get("Content-Length")}
        except Exception as exc:  # noqa: BLE001
            raise FetchError("无法访问模型来源 %s：%s"
                             % (url, str(exc)[:150])) from exc
    repo = item.get("hf_repo")
    try:
        from huggingface_hub import HfApi
    except ImportError as exc:
        raise FetchError("缺少 huggingface_hub：pip install huggingface_hub") from exc
    try:
        info = HfApi().model_info(repo)
    except Exception as exc:  # noqa: BLE001
        raise FetchError("无法访问模型来源 %s：%s" % (repo, str(exc)[:150])) from exc
    return {"name": name, "repo": repo, "sha": getattr(info, "sha", None),
            "last_modified": str(getattr(info, "lastModified", "") or "")}
