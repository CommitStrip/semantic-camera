"""model_jobs.py —— 模型下载与验证的后台任务。

为什么需要：拉一个理解模型要几分钟（实测 2GB 复用缓存 19 秒，冷启动更久），
验证要真跑一次推理（首次含加载，实测 13–18 秒）。放在 HTTP 请求里会超时，
用户看到页面卡住又点一次，于是两份下载同时写同一个目录——目录被写坏，
而且没人知道坏在哪。这里把长动作变成后台任务：请求立刻返回任务号，
界面轮询进度，同一模型不会并发下载两份。

纪律：任务只记录真实发生的步骤。失败就写失败原因，不写“可能已成功”；
进度数字只来自实际完成的阶段，不按时间估算。
"""

from __future__ import annotations

import threading
import time
import uuid

#: 已完成任务最多保留条数：内存里只留最近若干条，不无限增长。
MAX_FINISHED = 20

_LOCK = threading.Lock()
_JOBS = {}
_ACTIVE = {}


class JobBusy(RuntimeError):
    """同一模型已有任务在跑。"""


def _prune():
    """清掉多余的已完成任务（调用方已持锁）。"""
    finished = [(job["started_at"], key) for key, job in _JOBS.items()
                if job["state"] != "running"]
    finished.sort()
    for _ts, key in finished[:max(0, len(finished) - MAX_FINISHED)]:
        _JOBS.pop(key, None)


def start(kind, name, func, *, step=None):
    """启动后台任务。func(log) 执行实际动作并返回结果字典。

    kind: pull / verify 等；name: 模型名（用于去重）。
    返回任务快照；同 (kind, name) 已在跑时抛 JobBusy。
    """
    key = "%s:%s" % (kind, name)
    with _LOCK:
        existing = _ACTIVE.get(key)
        if existing is not None and _JOBS.get(existing, {}).get("state") == "running":
            raise JobBusy("%s 已有任务在跑" % (name,))
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "kind": kind,
            "name": name,
            "state": "running",
            "step": step or "",
            "log": [],
            "started_at": round(time.time(), 3),
            "finished_at": None,
            "result": None,
            "error": None,
        }
        _JOBS[job_id] = job
        _ACTIVE[key] = job_id
        _prune()

    def _log(text):
        with _LOCK:
            entry = _JOBS.get(job_id)
            if entry is not None and len(entry["log"]) < 50:
                entry["log"].append({"t_s": round(time.time() - job["started_at"], 1),
                                    "text": str(text)[:400]})

    def _run():
        try:
            result = func(_log)
        except Exception as exc:  # noqa: BLE001 - 失败必须如实落到任务里
            with _LOCK:
                entry = _JOBS.get(job_id)
                if entry is not None:
                    entry["state"] = "failed"
                    entry["error"] = "%s: %s" % (type(exc).__name__, str(exc)[:300])
                    entry["finished_at"] = round(time.time(), 3)
                _ACTIVE.pop(key, None)
            return
        with _LOCK:
            entry = _JOBS.get(job_id)
            if entry is not None:
                entry["state"] = "done"
                entry["result"] = result
                entry["finished_at"] = round(time.time(), 3)
            _ACTIVE.pop(key, None)

    thread = threading.Thread(target=_run, name="model-job-%s" % (kind,),
                              daemon=True)
    thread.start()
    return snapshot(job_id)


def snapshot(job_id):
    """任务当前快照；不存在返回 None。"""
    with _LOCK:
        job = _JOBS.get(job_id)
        return dict(job, log=list(job["log"])) if job is not None else None


def latest(name=None):
    """最近一个任务（可按模型名过滤）；没有返回 None。"""
    with _LOCK:
        items = [job for job in _JOBS.values()
                 if name is None or job["name"] == name]
        if not items:
            return None
        job = max(items, key=lambda item: item["started_at"])
        return dict(job, log=list(job["log"]))


def running():
    """当前正在跑的任务列表。"""
    with _LOCK:
        return [dict(job, log=list(job["log"])) for job in _JOBS.values()
                if job["state"] == "running"]


def reset():
    """清空任务表（测试用）。"""
    with _LOCK:
        _JOBS.clear()
        _ACTIVE.clear()

