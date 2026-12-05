"""真实模型 + 真实子进程的端到端验证（非 mock）。

用本机已有的 InternVL3_5-1B 与合法素材跑一次完整推理，证明：
1. 模型确实在**子进程**里加载（pid 不同）；
2. 主进程不加载模型（自身 RSS 不因模型暴涨）；
3. 结果文本非空、usage 结构完整；
4. 关闭后子进程消失。

素材：work/bench-material 下的既有视频（不新增付费调用、不上传）。
"""

from __future__ import annotations

import os
import sys
import time

import pytest

pytestmark = [
    pytest.mark.skipif(sys.platform != "win32", reason="Windows subprocess"),
]

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = (r"C:\Users\Mr.X\.cache\huggingface\hub"
         r"\models--OpenGVLab--InternVL3_5-1B-Instruct"
         r"\snapshots\5648fa26ff23acaba53588936d9f1dfaf305f522")
VIDEO = os.path.join(REPO, "work", "bench-material",
                     "Burglary033-1080p.mp4")


def _frames(n=1):
    import cv2
    cap = cv2.VideoCapture(VIDEO)
    out = []
    idx = 0
    while len(out) < n:
        ok, frame = cap.read()
        if not ok:
            break
        if idx in (0, 30, 60):
            out.append(frame)
        idx += 1
    cap.release()
    return out


@pytest.mark.skipif(not os.path.isdir(MODEL),
                    reason="本机无该模型快照，明确跳过而不是假通过")
@pytest.mark.skipif(not os.path.isfile(VIDEO),
                    reason="缺少合法素材，明确跳过")
def test_real_model_runs_in_subprocess():
    import psutil
    from scam.win11_l3_process import SubprocessL3Backend

    main_pid = os.getpid()
    before_rss = psutil.Process(main_pid).memory_info().rss
    backend = SubprocessL3Backend(
        model_path=MODEL, max_new_tokens=64,
        timeout_s=600.0, infer_timeout_s=300.0, load_timeout_s=300.0)
    try:
        warm = backend.warmup()
        assert warm["ok"] is True, warm
        worker_pid = warm["pid"]
        assert worker_pid and worker_pid != main_pid, "模型必须在独立进程"
        assert psutil.pid_exists(worker_pid)

        frames = _frames(1)
        assert frames, "素材读不到帧"
        started = time.time()
        output = backend.understand_frames(
            "用一句话描述画面内容。", frames, [{}])
        elapsed = round(time.time() - started, 1)

        assert isinstance(output, dict)
        text = output.get("text") or ""
        assert text.strip(), "真实模型必须产出文本"
        assert output.get("worker_pid") == worker_pid
        # 本地模型没有服务端回传 usage：结果是**未知**（None），不是伪造的 0。
        # 这条与第 6/7 轮确立的口径一致：拿不到就记未知。
        assert "usage" in output
        assert output["usage"] is None, (
            "本地推理没有服务端用量，必须是未知(None)而不是编造值")
        after_rss = psutil.Process(main_pid).memory_info().rss
        grown_mb = (after_rss - before_rss) / 2 ** 20
        print("[real-subprocess] pid=%s text_len=%d elapsed=%ss "
              "main_rss_grown_mb=%.0f" % (worker_pid, len(text), elapsed,
                                           grown_mb))
        # 主进程不应因加载 1B 模型而暴涨（模型在子进程里）
        assert grown_mb < 1500, "主进程内存暴涨说明模型被加载到了主进程"
    finally:
        backend.close()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and psutil.pid_exists(worker_pid):
        time.sleep(0.1)
    assert not psutil.pid_exists(worker_pid), "关闭后不得留下子进程"