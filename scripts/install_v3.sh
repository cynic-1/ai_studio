#!/usr/bin/env bash
set -euo pipefail
project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$project_dir"

python -m venv .venv-v3
.venv-v3/bin/pip install -r requirements-v3.txt
npm --prefix frontend ci
npm --prefix frontend run build

mkdir -p data
.venv-v3/bin/python -m backend.migration --manifest data/v3-migration-manifest.json

echo "安装与安全迁移完成。"
echo "检查 data/v3-migration-manifest.json 后，运行 ./start_v3.sh。"
echo "如需 systemd 常驻，再运行 ./scripts/install_v3_systemd.sh。"

