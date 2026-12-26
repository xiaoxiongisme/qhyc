#!/usr/bin/env bash
# CL-20261226-18：L2 后复权影子对拍宿主入口（采集 /data 水位并传入容器，只读对拍 + 仅写影子日志）
set -euo pipefail
DP=$(df -P /data | awk 'NR==2{print $5}' | tr -d '%')
cd /Docker/qhyc
docker exec -w /app -e PYTHONPATH=/app qhyc-api \
  python scripts/ops/shadow_l2_recon.py --data-pct "$DP" --apply
