#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

api_port="${H3_FRONT_PORT:-8190}"
api_host="${H3_FRONT_HOST:-127.0.0.1}"
access_host="${H3_ACCESS_HOST:-$api_host}"
python_bin="${PWD}/.venv-v3/bin/python"

if [[ ! -x "$python_bin" ]]; then
  echo "缺少 .venv-v3，请先运行 ./scripts/install_v3.sh" >&2
  exit 1
fi
if [[ ! -f frontend/dist/index.html ]]; then
  echo "缺少前端构建产物，请在 frontend 目录运行 npm ci && npm run build" >&2
  exit 1
fi

if systemctl --user is-enabled h3-studio-v3-api.service --quiet 2>/dev/null; then
  # 真正的旧版只保留在 legacy 名称下；h3-studio 是 3.0 兼容别名。
  if systemctl --user is-active h3-studio-legacy.service --quiet 2>/dev/null; then
    systemctl --user stop h3-studio-legacy.service
  fi
  systemctl --user restart h3-studio-v3-worker.service h3-studio.service
  service_env="$(systemctl --user show h3-studio-v3-api.service --property=Environment --value 2>/dev/null || true)"
  if [[ "$service_env" =~ H3_ACCESS_HOST=([^[:space:]]+) ]]; then
    access_host="${BASH_REMATCH[1]}"
  fi
  echo "H3 Studio 3.0 已重启：http://${access_host}:${api_port}"
  exit 0
fi

if [[ -f worker.v3.pid ]]; then
  kill "$(<worker.v3.pid)" 2>/dev/null || true
fi
if [[ -f api.v3.pid ]]; then
  kill "$(<api.v3.pid)" 2>/dev/null || true
fi

nohup "$python_bin" -m backend.worker > worker.v3.log 2>&1 &
echo $! > worker.v3.pid
nohup "$python_bin" -m uvicorn backend.app:app --host "$api_host" --port "$api_port" > api.v3.log 2>&1 &
echo $! > api.v3.pid

for _ in $(seq 1 20); do
  if curl -fsS "http://127.0.0.1:${api_port}/api/v2/health" >/dev/null 2>&1; then
    echo "H3 Studio 3.0 已启动：http://${access_host}:${api_port}"
    exit 0
  fi
  sleep 0.5
done
echo "启动失败，请查看 api.v3.log 与 worker.v3.log" >&2
exit 1
