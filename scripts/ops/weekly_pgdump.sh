#!/bin/bash
# Weekly full pg_dump (custom format) — 容量受控、TOC 校验、状态可见。
#
# CL-20261112-06 P1：旧版按固定份数保留（retain-7，用 tail 截掉第 8 份起），
# 单份约 7.6G × 7 ≈ 53G，而 /dev/vda2 当时仅剩 34G —— 周备份会把系统盘撑爆，
# 且从未做过完整性校验、异地未配置也无人知晓。本版：
#   * 写前空间预检（峰值 ≈ 2× 上次 dump：容器内临时文件 + 宿主副本）；
#   * pg_restore --list 双重校验（容器内原件 + 宿主副本，后者走只读 bind mount，
#     零拷贝）；不通过则 ABORT，绝不把坏 dump 当备份；
#   * 按 BACKUP_MAX_TOTAL_GB 动态删最旧（至少留 1 份），不再是固定份数；
#   * 状态写 /app/runtime/backup_health.json 对应的宿主 bind mount，供
#     alerting._check_backup_capacity 与 OPS-BACKUP-CAPACITY-SAFE 读取；
#   * BACKUP_REMOTE_DIR 配置即异地复制，未配置则在状态里显式记 false。
#
# CL-20261112-08（2026-11-29）：本机（Windows）接管历史副本，云端改为中转站。
#   * 本机 qhyc_pull_backup.sh 周度拉取，落地校验后删除云端副本（云端 0 份常态）；
#   * 本机回写 backup_offsite.json（updated_at/local_copies/verified）；
#   * 本脚本据此判定 remote_configured，并提供 CLOUD_RELAY 中转模式：
#     云端 0 份 + 异地副本新鲜且已校验 → 状态保持合法（last_restore_list_ok 沿用上次值），
#     异地超期/缺失/未校验 → remote_configured=false，告警与守卫立即转 FAIL。
#   这样「删空云端」不再是盲区，而是有对账条件的合法状态。
#
# 生产 crontab 由 task_runner 包装、显式用解释器调用本仓内脚本（CL-20261227-01）：
#   30 4 * * 0  cron_weekly_pgdump       → /bin/bash /Docker/qhyc/scripts/ops/weekly_pgdump.sh
#   15 8 * * *  cron_backup_health_daily → /bin/bash /Docker/qhyc/scripts/ops/weekly_pgdump.sh --report-only
# 仓内脚本 git mode 为 100644（无 +x），因此**禁止**裸路径直调；旧的宿主副本
# /home/ubuntu/qhyc_work/scripts/weekly_pgdump.sh 已退役，不再是生产执行源。
#
# 用法：
#   ./weekly_pgdump.sh                 # 正式 dump
#   ./weekly_pgdump.sh --report-only  # 只算容量 + 校验现有最新 dump + 刷新状态
set -euo pipefail

D=${BACKUP_DIR:-$HOME/qhyc_work/backup/pgdump}
STATE=${BACKUP_HEALTH_FILE:-$HOME/qhyc_work/share/runtime/backup_health.json}
MAX_TOTAL_GB=${BACKUP_MAX_TOTAL_GB:-25}
MIN_FREE_GB=${BACKUP_MIN_FREE_GB:-20}
RESERVE_GB=${BACKUP_RESERVE_GB:-8}
REMOTE_DIR=${BACKUP_REMOTE_DIR:-}
# 中转模式：云端不再长期保存历史副本，历史由本机（异地）接管。
# 0 = 关闭（回退到"云端自行保留多份"的老语义）
CLOUD_RELAY=${BACKUP_CLOUD_RELAY:-1}
# 本机回写的异地副本状态（由 qhyc_pull_backup.sh 写，宿主 bind mount 到 /app/runtime）
OFFSITE_STATE=${BACKUP_OFFSITE_STATE:-$HOME/qhyc_work/share/runtime/backup_offsite.json}
# 异地副本超过该天数未刷新即视为失效（周备份 + 2 天缓冲）
OFFSITE_MAX_AGE_DAYS=${BACKUP_OFFSITE_MAX_AGE_DAYS:-9}
IMG=$(docker inspect qhyc-timescaledb --format '{{.Config.Image}}' 2>/dev/null \
      || echo timescale/timescaledb:2.17.1-pg16)
mkdir -p "$D" "$(dirname "$STATE")"

bytes_of() { find "$D" -maxdepth 1 -name 'pgdump_*.dump' -printf '%s\n' 2>/dev/null \
             | awk '{s+=$1} END{print s+0}'; }
TOTAL_BYTES=$(bytes_of)
TOTAL_GB=$(awk -v b="$TOTAL_BYTES" 'BEGIN{printf "%.2f", b/1073741824}')
FREE_GB=$(df -BG --output=avail / | tail -1 | tr -dc '0-9')
newest_name() {
    local f
    f=$(ls -1t "$D"/pgdump_*.dump 2>/dev/null | head -1 || true)
    if [ -n "$f" ]; then basename "$f"; fi
}

# 只读 bind mount 校验 custom-format 目录，7.6G 零拷贝
toc_ok() {
    [ -n "${1:-}" ] || return 1
    timeout 300 docker run --rm -v "$D":/b:ro --entrypoint pg_restore "$IMG" \
        --list "/b/$1" >/dev/null 2>&1
}

# 读本机回写的异地副本状态，输出 "at|copies|verified|age_days"
# 文件不存在/不可解析 → 空值 + 999 天（视为失效），绝不默认"已异地"
offsite_info() {
    [ -f "$OFFSITE_STATE" ] || { echo "|0|false|999"; return 0; }
    python3 - "$OFFSITE_STATE" <<'PY' 2>/dev/null || echo "|0|false|999"
import datetime as dt, json, sys, time
try:
    d = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    print("|0|false|999"); raise SystemExit
at = str(d.get("updated_at") or "")
cp = int(d.get("local_copies") or 0)
ver = "true" if d.get("verified") else "false"
age = 999
if at:
    try:
        t = dt.datetime.fromisoformat(at.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        age = int((time.time() - t.timestamp()) // 86400)
    except Exception:
        age = 999
print(f"{at}|{cp}|{ver}|{age}")
PY
}

prev_ok() {   # 沿用上一次的 TOC 校验结论（云端 0 份时无可校验对象）
    local v=false
    if [ -f "$STATE" ]; then
        v=$(python3 -c "import json,sys;d=json.load(open(sys.argv[1]));print('true' if d.get('last_restore_list_ok') else 'false')" \
            "$STATE" 2>/dev/null || echo false)
    fi
    echo "$v"
}

write_state() {   # $1=toc_ok(true/false/keep)  $2=note  $3=last_dump
    local ok_arg="$1"
    local off_at="" off_cp=0 off_ver=false off_age=999
    if [ -f "$OFFSITE_STATE" ]; then
        IFS='|' read -r off_at off_cp off_ver off_age < <(offsite_info)
    fi
    # 异地副本有效 = 份数≥1 且已校验 且 未超期
    local remote=false
    [ -n "$REMOTE_DIR" ] && remote=true
    if [ "${off_cp:-0}" -ge 1 ] && [ "$off_ver" = "true" ] \
       && [ "${off_age:-999}" -le "$OFFSITE_MAX_AGE_DAYS" ]; then
        remote=true
    fi
    local relay=false
    [ "$CLOUD_RELAY" = "1" ] && relay=true
    local copies
    copies=$(find "$D" -maxdepth 1 -name 'pgdump_*.dump' | wc -l | tr -d ' ')
    local ok="$ok_arg"
    [ "$ok" = "keep" ] && ok=$(prev_ok)
    # 云端 0 份：只有异地副本有效时才允许沿用结论，否则判 false（链路断裂）
    if [ "$copies" -eq 0 ]; then
        if [ "$remote" = "true" ]; then ok=$(prev_ok); else ok=false; fi
    fi
    local t
    t=$(bytes_of)
    local tg fg
    tg=$(awk -v b="$t" 'BEGIN{printf "%.2f", b/1073741824}')
    fg=$(df -BG --output=avail / | tail -1 | tr -dc '0-9')
    cat > "$STATE.tmp" <<JSON
{
  "updated_at": "$(date -Is)",
  "total_gb": ${tg},
  "free_gb": ${fg},
  "max_total_gb": ${MAX_TOTAL_GB},
  "min_free_gb": ${MIN_FREE_GB},
  "remote_configured": ${remote},
  "relay_mode": ${relay},
  "offsite_last_pull": "${off_at}",
  "offsite_copies": ${off_cp:-0},
  "offsite_verified": ${off_ver},
  "offsite_age_days": ${off_age:-999},
  "last_restore_list_ok": ${ok},
  "last_dump": "${3}",
  "copies": ${copies},
  "note": "${2}"
}
JSON
    mv "$STATE.tmp" "$STATE"
}

# 按总量上限删最旧，至少保留 1 份
prune() {
    local total n oldest sz
    total=$(bytes_of)
    while :; do
        n=$(find "$D" -maxdepth 1 -name 'pgdump_*.dump' | wc -l)
        [ "$n" -le 1 ] && break
        awk -v b="$total" -v m="$MAX_TOTAL_GB" \
            'BEGIN{exit !(b/1073741824 > m)}' || break
        oldest=$(ls -1t "$D"/pgdump_*.dump | tail -1)
        sz=$(stat -c %s "$oldest")
        rm -f "$oldest"
        total=$((total - sz))
        echo "$(date) prune $(basename "$oldest") (${sz}B)"
    done
}

if [ "${1:-}" = "--report-only" ]; then
    n=$(newest_name)
    if [ -z "$n" ]; then
        # 中转模式的正常态：云端副本已被本机拉走并删除。write_state 会依据
        # backup_offsite.json 的新鲜度决定沿用上次 TOC 结论还是判 false。
        write_state keep "no cloud copy (relay mode; offsite holds history)" ""
        echo "$(date) report-only: 云端无 dump（中转模式），异地副本接管"
        exit 0
    fi
    ok=false
    if toc_ok "$n"; then ok=true; fi
    write_state "$ok" "report-only TOC verification of newest dump" "$n"
    echo "$(date) report-only: total=${TOTAL_GB}G free=${FREE_GB}G toc_ok=${ok} newest=${n}"
    exit 0
fi

# ---- 写前空间预检：峰值 ≈ 2× 上次 dump ----
last=$(newest_name)
last_bytes=0
if [ -n "$last" ]; then last_bytes=$(stat -c %s "$D/$last"); fi
EST_GB=$(awk -v b="$last_bytes" 'BEGIN{printf "%.1f", b/1073741824*2}')
NEED=$(awk -v f="$FREE_GB" -v e="$EST_GB" -v r="$RESERVE_GB" \
       'BEGIN{print (f-e < r) ? 1 : 0}')
if [ "$NEED" = "1" ]; then
    echo "$(date) WARN free=${FREE_GB}G est=${EST_GB}G reserve=${RESERVE_GB}G → prune" >&2
    prune
    FREE_GB=$(df -BG --output=avail / | tail -1 | tr -dc '0-9')
    NEED=$(awk -v f="$FREE_GB" -v e="$EST_GB" -v r="$RESERVE_GB" \
           'BEGIN{print (f-e < r) ? 1 : 0}')
    if [ "$NEED" = "1" ]; then
        write_state false "ABORT 空间不足 free=${FREE_GB}G est=${EST_GB}G" "$last"
        echo "$(date) ABORT: 空间不足，未执行 pg_dump（DB 未受影响）" >&2
        exit 1
    fi
fi

TS=$(date +%Y%m%d_%H%M%S)
IN=/tmp/pgdump_$TS.dump
OUT=$D/pgdump_$TS.dump
NAME=$(basename "$OUT")

docker exec qhyc-timescaledb pg_dump -U futures -Fc -d futures -f "$IN"
# 容器内原件先校验 TOC，坏 dump 不复制到宿主
if ! docker exec qhyc-timescaledb pg_restore --list "$IN" >/dev/null 2>&1; then
    docker exec qhyc-timescaledb rm -f "$IN"
    write_state false "ABORT 容器内 dump TOC 校验失败" "$last"
    echo "$(date) ABORT: 容器内 dump TOC 校验失败" >&2
    exit 1
fi
docker cp "qhyc-timescaledb:$IN" "$OUT.part" >/dev/null
docker exec qhyc-timescaledb rm -f "$IN"
SZ=$(stat -c %s "$OUT.part")
if [ "$SZ" -lt 104857600 ]; then
    write_state false "ABORT dump too small ${SZ}B" "$last"
    echo "$(date) ABORT: dump too small ${SZ}B, keep .part for diagnosis" >&2
    exit 1
fi
mv "$OUT.part" "$OUT"
# 宿主副本再校验一次（docker cp 也可能截断）
if ! toc_ok "$NAME"; then
    write_state false "ABORT 宿主副本 TOC 校验失败" "$NAME"
    echo "$(date) ABORT: 宿主副本 TOC 校验失败，请检查 $OUT" >&2
    exit 1
fi

prune
if [ -n "$REMOTE_DIR" ]; then
    mkdir -p "$REMOTE_DIR"
    cp "$OUT" "$REMOTE_DIR/$NAME"
    echo "$(date) remote copy -> $REMOTE_DIR/$NAME"
fi
write_state true "weekly pg_dump ok size=${SZ}B" "$NAME"
echo "$(date) pg_dump done: $(du -h "$OUT" | cut -f1) size=${SZ}B total=$(bytes_of)B free=${FREE_GB}G"
