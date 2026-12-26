#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

if [[ ! -x ".venv/bin/python" ]]; then
  echo "[macOS] 尚未初始化 .venv，请先运行 ./deploy/install-macos.sh" >&2
  exit 1
fi

exec .venv/bin/python -m scam.macos "$@"
