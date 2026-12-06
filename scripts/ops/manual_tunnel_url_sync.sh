#!/usr/bin/env bash
# CL-20261206-09: 把 Cloudflare Quick Tunnel 当前 HTTPS 域名同步到人工信号设置。
# 临时隧道重启后 trycloudflare.com 域名会变化；若不同步，PushPlus 消息里的
# 回执链接会指向失效域名。脚本每分钟运行，只在域名变化时写库。
set -euo pipefail

TUNNEL="${QHYC_TUNNEL_CONTAINER:-qhyc-manual-tunnel}"
PG="${QHYC_PG_CONTAINER:-qhyc-timescaledb}"
LOG_PREFIX="[$(date -Is)] manual_tunnel_url_sync"

if ! docker ps --format '{{.Names}}' | grep -qx "$TUNNEL"; then
    echo "$LOG_PREFIX: tunnel container '$TUNNEL' is not running" >&2
    exit 1
fi

url="$(docker logs "$TUNNEL" 2>&1 | grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' | tail -1 || true)"
if [[ -z "$url" ]]; then
    echo "$LOG_PREFIX: no trycloudflare URL found in container logs" >&2
    exit 1
fi
# 白名单校验：只接受 cloudflared 官方临时域名格式，杜绝SQL拼接注入。
if [[ ! "$url" =~ ^https://[a-z0-9-]+\.trycloudflare\.com$ ]]; then
    echo "$LOG_PREFIX: unexpected tunnel URL: $url" >&2
    exit 1
fi

current="$(docker exec "$PG" psql -U futures -d futures -tAc \
    "SELECT public_base_url FROM manual_trading.setting WHERE id" | tr -d '[:space:]' || true)"
if [[ "$current" == "$url" ]]; then
    # 静默：每分钟执行，避免日志无意义增长。
    exit 0
fi

printf "UPDATE manual_trading.setting SET public_base_url='%s', updated_at=now() WHERE id;\n" "$url" \
    | docker exec -i "$PG" psql -U futures -d futures -v ON_ERROR_STOP=1 >/dev/null
echo "$LOG_PREFIX: public_base_url updated -> $url"
