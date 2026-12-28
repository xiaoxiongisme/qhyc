#!/usr/bin/env bash
# CL-20261206-09 / CL-20261213-06: 人工回执域名健康守护。
# 固定域名模式（当前）：public_base_url 钉为固定域名（如 https://qh6688.ccwu.cc），
# 入口由 Named Tunnel 提供，域名不再漂移。脚本不再从临时隧道日志抓域名覆盖 DB，
# 只每分钟探测 /health 可达性；不可达时告警，避免静默失效。
#
# CL-20261229-03（12-28 实证）：12-28 14:00–18:20 域名不可达期间，本脚本每分钟
# 失败一次且每次都直调 send_pushplus 告警 = 约 261 次请求/4.3h，独自击穿 pushplus
# 账号当日 200 次额度（qhyc 其余告警随后全部被 code=900 拒绝并落 spool，与每 10
# 分钟重放叠加成正反馈 jobfail 风暴）。修复：
#   1) 告警改走统一入口 send_notify（受客户端预算 / 优先级 / 通道暂停门控约束），
#      显式 priority=critical 保证交易时段即时到达；
#   2) 告警冷却状态落 runtime/manual_tunnel_alert.state：同一不可达状态只在首次
#      立即告警，其后每个冷却期（默认 1h）最多提醒一次；恢复后清除状态，下次故障
#      重新即时告警。探测退出码仍为 1（真实故障，jobfail 照常计数/汇总）。
set -euo pipefail

PG="${QHYC_PG_CONTAINER:-qhyc-timescaledb}"
LOG_PREFIX="[$(date -Is)] manual_tunnel_url_sync"
STATE_DIR="${QHYC_STATE_DIR:-/Docker/qhyc/runtime}"
ALERT_STATE_FILE="${QHYC_TUNNEL_ALERT_STATE:-$STATE_DIR/manual_tunnel_alert.state}"
ALERT_COOLDOWN_SEC="${QHYC_TUNNEL_ALERT_COOLDOWN_SEC:-3600}"

url="$(docker exec "$PG" psql -U futures -d futures -tAc \
    "SELECT public_base_url FROM manual_trading.setting WHERE id" | tr -d '[:space:]' || true)"
if [[ -z "$url" ]]; then
    echo "$LOG_PREFIX: empty public_base_url in setting" >&2
    exit 1
fi
# 白名单校验：只接受 https 固定域名，杜绝SQL拼接注入。
if [[ ! "$url" =~ ^https://[a-zA-Z0-9.-]+$ ]]; then
    echo "$LOG_PREFIX: unexpected base url: $url" >&2
    exit 1
fi

# CL-20261213-04/06: 探测当前回执域名真实可达（/health 返回 200）。
# 不可达不写库（固定域名由人工在 CF 后台维护，脚本无权也无需改写），仅告警。
# CL-20261214-07: 单次探测零容忍会把正常运维瞬态误判为域名故障——
#   实证 2026-12-14 18:09 http=000(curl超时)、20:53 http=502(与 qhyc-api 重启
#   12:53:02Z 重合)，而当前域名 10 连探全 200、隧道与 CF 路由均正常，属误报。
#   改为有限重试：连续 PROBE_MAX 次均不可达才告警；任一成功即视为可达（fail-open
#   仅限瞬态恢复，持久故障仍会在重试耗尽后告警）。
PROBE_MAX="${QHYC_HEALTH_RETRIES:-3}"
PROBE_GAP="${QHYC_HEALTH_GAP_SEC:-2}"
code="000"
for ((i=1; i<=PROBE_MAX; i++)); do
    code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 8 "${url}/health" 2>/dev/null || echo 000)"
    if [[ "$code" == "200" ]]; then
        break
    fi
    if (( i < PROBE_MAX )); then
        sleep "$PROBE_GAP"
    fi
done
if [[ "$code" != "200" ]]; then
    echo "$LOG_PREFIX: reply url not reachable after ${PROBE_MAX} tries (last http=$code): $url" >&2
    now_epoch="$(date +%s)"
    last_alert=0
    if [[ -f "$ALERT_STATE_FILE" ]]; then
        last_alert="$(cat "$ALERT_STATE_FILE" 2>/dev/null || echo 0)"
        [[ "$last_alert" =~ ^[0-9]+$ ]] || last_alert=0
    fi
    if (( now_epoch - last_alert >= ALERT_COOLDOWN_SEC )); then
        # CL-20261229-03: 统一入口 + 客户端治理（告警失败不影响主流程）。
        api="${QHYC_API_CONTAINER:-qhyc-api}"
        docker exec -w /app -e PYTHONPATH=/app "$api" python -c "
from app.notify.pushplus import send_notify
send_notify('S2回执域名已变更',
            '人工交易回执域名当前不可达，请检查命名隧道容器与 CF 路由配置；脚本不会自动改写固定域名。',
            source='manual_tunnel', category='alert', priority='critical')
" >/dev/null 2>&1 || echo "$LOG_PREFIX: drift alert push failed (non-fatal)" >&2
        mkdir -p "$(dirname "$ALERT_STATE_FILE")" 2>/dev/null || true
        echo "$now_epoch" > "$ALERT_STATE_FILE" 2>/dev/null || true
        echo "$LOG_PREFIX: drift alert emitted (cooldown ${ALERT_COOLDOWN_SEC}s)" >&2
    else
        echo "$LOG_PREFIX: drift alert suppressed (cooldown; last_alert=${last_alert})" >&2
    fi
    exit 1
fi
# 恢复：清除告警冷却状态（下次故障重新即时告警）。
if [[ -f "$ALERT_STATE_FILE" ]]; then
    rm -f "$ALERT_STATE_FILE" || true
fi
# 静默：每分钟执行，可达时不产生日志。
exit 0
