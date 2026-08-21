#!/usr/bin/env bash
set -euo pipefail
project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
unit_dir="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
api_host="${H3_FRONT_HOST:-127.0.0.1}"
access_host="${H3_ACCESS_HOST:-$api_host}"
mkdir -p "$unit_dir"

sed -e "s|@@PROJECT_DIR@@|${project_dir}|g" \
    -e "s|@@API_HOST@@|${api_host}|g" \
    -e "s|@@ACCESS_HOST@@|${access_host}|g" \
    "$project_dir/scripts/systemd/h3-studio-v3-api.service" > "$unit_dir/h3-studio-v3-api.service"
sed "s|@@PROJECT_DIR@@|${project_dir}|g" "$project_dir/scripts/systemd/h3-studio-v3-worker.service" > "$unit_dir/h3-studio-v3-worker.service"
cp "$project_dir/scripts/systemd/h3-studio.target" "$unit_dir/h3-studio.target"
cp "$project_dir/scripts/systemd/h3-studio.service" "$unit_dir/h3-studio.service.new"
# 只在首次迁移时停掉历史 API 别名或 2.x unit。已经安装为聚合服务后，
# 重新运行脚本不应先停掉整组服务，最后的 restart 会完成平滑更新。
if [[ -L "$unit_dir/h3-studio.service" ]]; then
  systemctl --user stop h3-studio.service || true
elif [[ -f "$unit_dir/h3-studio.service" ]] && \
     ! grep -q "H3 Studio 3.0 compatibility aggregate" "$unit_dir/h3-studio.service"; then
  systemctl --user stop h3-studio.service || true
  mv "$unit_dir/h3-studio.service" "$unit_dir/h3-studio-legacy.service"
fi
sed -e "s|@@PROJECT_DIR@@|${project_dir}|g" \
    -e "s|@@API_HOST@@|${api_host}|g" \
    "$project_dir/scripts/systemd/h3-studio-legacy.service" > "$unit_dir/h3-studio-legacy.service"
rm -f "$unit_dir/h3-studio.service"
mv "$unit_dir/h3-studio.service.new" "$unit_dir/h3-studio.service"

systemctl --user daemon-reload
systemctl --user disable h3-studio-legacy.service 2>/dev/null || true
# h3-studio.service is the sole boot entry.  It pulls in the target and both
# children, avoiding competing restart/start jobs from multiple WantedBy links.
systemctl --user disable h3-studio-v3-worker.service h3-studio-v3-api.service h3-studio.target 2>/dev/null || true
systemctl --user enable h3-studio.service
systemctl --user restart h3-studio.service
echo "兼容入口 h3-studio.service 已聚合 H3 Studio 3.0 API 与 Worker；旧版仅保留为 h3-studio-legacy.service。"
echo "H3 Studio 3.0 systemd 服务已启用：http://${access_host}:8190"
