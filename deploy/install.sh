#!/usr/bin/env bash
# install.sh —— 语义摄像头 NVR 一键部署（Linux）
set -euo pipefail
cd "$(dirname "$0")/.."

# 无 sudo dry-run：--dry-run [输出路径]（缺省 /tmp/scam-nvr.service）。
# 只渲染 unit（单一真值 = scam.linux_unit），在 venv/pip/配置模板/任何
# sudo、systemctl（daemon-reload/enable/start）之前退出——不安装、不注册。
if [ "${1:-}" = "--dry-run" ]; then
    if ! command -v python3 &>/dev/null; then
        echo "错误：需要 Python 3.10+"; exit 1
    fi
    UNIT_OUT="${2:-/tmp/scam-nvr.service}"
    mkdir -p "$(dirname "$UNIT_OUT")"
    python3 -m scam.linux_unit render \
        --user "${SERVICE_USER:-$USER}" \
        --workdir "$(pwd)" > "$UNIT_OUT"
    echo "=== dry-run 完成（只渲染，未安装） ==="
    echo "unit 已写入: $UNIT_OUT"
    echo "合同键位: ExecStart=… -m scam.linux_nvr / 绝对 WorkingDirectory / User / Restart=always / KillSignal=SIGTERM"
    echo "复核上述文件后再运行不带 --dry-run 的完整部署（需要 sudo）"
    exit 0
fi

echo "=== 语义摄像头 NVR 部署 ==="

# 1. Python 环境
if ! command -v python3 &>/dev/null; then
    echo "错误：需要 Python 3.10+"; exit 1
fi
echo "[1/5] Python $(python3 --version | cut -d' ' -f2) ✓"

# 2. venv + 依赖
if [ ! -d .venv ]; then
    python3 -m venv .venv
fi
source .venv/bin/activate
pip install --quiet --upgrade pip
pip install --quiet numpy opencv-python-headless onnxruntime pillow
pip install --quiet -e .
echo "[2/5] 依赖安装（含项目本身） ✓"

# 3. vus 接入（可选——无 vus 时快系统仍可运行）
VUS_DIR="${VUS_DIR:-}"
if [ -n "$VUS_DIR" ] && [ -d "$VUS_DIR" ]; then
    pip install --quiet -e "$VUS_DIR"
    echo "[3/5] vus 已接入 ✓"
else
    echo "[3/5] vus 未安装（跳过——快系统不依赖 vus）"
fi

# 4. 配置模板
if [ ! -f cameras.json ]; then
    cat > cameras.json << 'EOCFG'
{
  "cameras": [
    {
      "id": "front-door",
      "enabled": true,
      "source": "rtsp://user:password@camera.example:554/Streaming/Channels/102",
      "detector": {"engine": "onnx", "model": "models/rtmdet-n-person.onnx",
                   "classes": ["person"], "conf": 0.4},
      "grid": {"rows": 18, "cols": 22},
      "zones": [],
      "schedule": [{"from": "00:00", "to": "23:59"}]
    }
  ]
}
EOCFG
    echo "[4/5] cameras.json 模板已生成（请修改 RTSP 地址和密码）"
else
    echo "[4/5] cameras.json 已存在（跳过）"
fi

# 4.5 检测模型存在性（缺失时该相机只跑门控——大声告警，绝不静默零检测）
MODEL="$(python3 - << 'EOPY'
import json
try:
    cfg = json.load(open("cameras.json", encoding="utf-8"))
    print(cfg["cameras"][0].get("detector", {}).get("model", ""))
except Exception:
    print("")
EOPY
)"
if [ -n "$MODEL" ] && [ ! -f "$MODEL" ]; then
    echo "警告: 检测模型缺失: $MODEL"
    echo "  请放置检测模型 ONNX（推荐 RTMDet）到该路径；"
    echo "  模型缺失时相机会值守但不会产生检测告警。"
fi

# 5. systemd 服务（单一真值：unit 内容由 scam.linux_unit 渲染，此处不内嵌第二份逻辑）
if [ -d /etc/systemd/system ]; then
    # 无 sudo 预览：先运行 `deploy/install.sh --dry-run [输出路径]`
    # （只渲染、不安装、不碰 systemd 目录），复核 unit 后再跑完整部署。
    python3 -m scam.linux_unit render \
        --user "${SERVICE_USER:-$USER}" \
        --workdir "$(pwd)" > /tmp/scam-nvr.service
    echo "[5/5] unit 渲染完成（sudo 前可 cat /tmp/scam-nvr.service 复核）"
    sudo cp /tmp/scam-nvr.service /etc/systemd/system/scam-nvr.service
    sudo systemctl daemon-reload
    echo "      systemd 服务已注册（sudo systemctl enable --now scam-nvr 启动）"
else
    echo "[5/5] 非 systemd 系统——请手动启动: python -m scam.linux_nvr"
fi

echo ""
echo "=== 部署完成 ==="
echo "启动: sudo systemctl enable --now scam-nvr"
echo "工作台: http://127.0.0.1:8600（NVR 本机；远程用 ssh -L 8600:127.0.0.1:8600 隧道）"
echo "日志: journalctl -u scam-nvr -f"
