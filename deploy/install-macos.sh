#!/usr/bin/env bash
set -euo pipefail

# Semantic Camera macOS 源码安装脚本
# 检查 Python >= 3.10、创建 .venv、安装依赖、准备 ~/Library/Application Support/semantic-camera

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

pick_python() {
  for cand in python3.12 python3.11 python3.10 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 /opt/homebrew/bin/python3 /usr/local/bin/python3 python3; do
    if command -v "$cand" >/dev/null 2>&1; then
      if "$cand" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null; then
        command -v "$cand"
        return 0
      fi
    fi
  done
  return 1
}

PYTHON_BIN="${PYTHON_BIN:-$(pick_python || true)}"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "[macOS] 未找到 Python >= 3.10，请先运行: brew install python@3.12" >&2
  exit 1
fi

echo "[macOS] 使用解释器: $PYTHON_BIN ($("$PYTHON_BIN" --version))"

if [[ ! -d ".venv" ]]; then
  "$PYTHON_BIN" -m venv .venv
fi

.venv/bin/python -m pip install --upgrade pip
.venv/bin/pip install -e ".[detect,vision]"

if [[ "${1:-}" == "--with-local-model" ]]; then
  .venv/bin/pip install -e ".[local-model]"
fi

if ! .venv/bin/python -c "import vus" >/dev/null 2>&1; then
  VUS_SRC="${SCAM_VUS_REPO:-git+https://github.com/CommitStrip/video-understanding-skill.git}"
  echo "[macOS] 安装上游观察引擎 VUS: $VUS_SRC"
  if [[ -d "$VUS_SRC" ]]; then
    .venv/bin/pip install --no-deps -e "$VUS_SRC"
  else
    .venv/bin/pip install --no-deps "$VUS_SRC"
  fi
fi

DATA_DIR="$HOME/Library/Application Support/semantic-camera"
mkdir -p "$DATA_DIR/storage" "$DATA_DIR/models"

if ! command -v ffmpeg >/dev/null 2>&1 && [[ ! -x "/opt/homebrew/bin/ffmpeg" ]] && [[ ! -x "/usr/local/bin/ffmpeg" ]]; then
  echo "[macOS] 提示：未检测到 ffmpeg（录像与片段导出需要），可通过 brew install ffmpeg 安装。"
fi

echo "[macOS] 安装完成。"
echo "  启动值守与工作台: ./deploy/start-macos.sh"
echo "  下载默认检测模型: .venv/bin/python scripts/fetch_models.py --model rtmdet-n-person"
