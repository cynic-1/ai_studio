#!/usr/bin/env bash
# H3 Studio 的稳定启动入口。3.0 已成为默认版本。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
exec ./start_v3.sh "$@"
