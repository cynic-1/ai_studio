#!/usr/bin/env bash
# 仅用于明确回退到旧版。日常启动请使用 ./start.sh。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

export H3_FRONT_PORT="${H3_FRONT_PORT:-8190}"
export COMFY_HOST="${COMFY_HOST:-127.0.0.1}"
export COMFY_PORT="${COMFY_PORT:-8188}"

if systemctl --user is-active h3-studio.service --quiet 2>/dev/null; then
  systemctl --user stop h3-studio.service
fi

if systemctl --user cat h3-studio-legacy.service >/dev/null 2>&1; then
  systemctl --user restart h3-studio-legacy.service
  echo "旧版 H3 Studio 已启动：http://localhost:${H3_FRONT_PORT}"
  exit 0
fi

if [[ -f server.pid ]]; then
  kill "$(<server.pid)" 2>/dev/null || true
  sleep 1
fi
pkill -f "python3 ${PWD}/server.py" 2>/dev/null || true
setsid nohup python3 "${PWD}/server.py" > server.log 2>&1 < /dev/null &

for _ in $(seq 1 10); do
  if curl -fsS "http://127.0.0.1:${H3_FRONT_PORT}/health" >/dev/null 2>&1; then
    echo "旧版 H3 Studio 已启动：http://localhost:${H3_FRONT_PORT}"
    exit 0
  fi
  sleep 0.5
done
echo "旧版启动失败，请查看 server.log" >&2
exit 1
