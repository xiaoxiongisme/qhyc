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

# CL-20261213-04: 写库前先验证新域名真实可达（/health 返回 200）。
# 隧道刚重启时域名虽出现在日志中，隧道可能尚未就绪；不可达则本轮不写库，
# 下一分钟重试，避免把失效链接写进 setting 并被推送到手机。
code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 8 "${url}/health" 2>/dev/null || echo 000)"
if [[ "$code" != "200" ]]; then
    echo "$LOG_PREFIX: new url not reachable (http=$code): $url" >&2
    exit 1
fi

printf "UPDATE manual_trading.setting SET public_base_url='%s', updated_at=now() WHERE id;\n" "$url" \
    | docker exec -i "$PG" psql -U futures -d futures -v ON_ERROR_STOP=1 >/dev/null
echo "$LOG_PREFIX: public_base_url updated -> $url"

# CL-20261213-04: 域名漂移告警。仅当旧域名非空且确实发生变化时推送，
# 提示用户以最新推送里的回执链接为准，避免旧消息里的失效链接造成误解。
# 告警失败不影响主流程（|| true）。
api="${QHYC_API_CONTAINER:-qhyc-api}"
docker exec -w /app -e PYTHONPATH=/app "$api" python -c "
from app.notify.pushplus import send_pushplus
send_pushplus('S2回执域名已变更', '人工交易回执域名已更新，请以最新一条推送中的回执链接为准；旧消息里的链接将失效。', retries=0)
" >/dev/null 2>&1 || echo "$LOG_PREFIX: drift alert push failed (non-fatal)" >&2
