#!/usr/bin/env bash
# CL-20261215-08：灾备可恢复性演练（把"备份成功"变成"可恢复"这个被检查的事实）
#
# 为什么需要它
# ------------
# 周备份脚本（weekly_pgdump.sh）每周报 "pg_dump done"，但它的校验只有
#   `pg_restore --list`（只验证 TOC 能否解析），**从未真正恢复过**。
# 同时 pg_dump 连续 4 个周日输出同一条警告：
#   "there are circular foreign-key constraints on this table: hypertable / chunk /
#    continuous_agg ... You might not be able to restore the dump without using
#    --disable-triggers or temporarily dropping the constraints."
# 这条警告从未被处理。第十一轮盲区扫描实测：
#   * schema 恢复到空库 → hypertable 数 = 0、通过父表查不到任何 K 线；
#   * 族级数据恢复 → 源 9,234,363 行 / 恢复后 189,325 行（压缩载荷未随 dump 落盘）。
# 即：**"备份每周成功"目前不能证明灾备可用**。本脚本就是把这件事变成每日可查的事实。
#
# 做法（与周备份同口径，full dump）
#   1. 空间预检（dump + 恢复后库约需 2.5× 当前库大小）；
#   2. pg_dump -Fc 全库；
#   3. 建临时库 + CREATE EXTENSION timescaledb；
#   4. **走 TimescaleDB 官方恢复流程**：timescaledb_pre_restore() → pg_restore
#      → timescaledb_post_restore()（压缩超表必须如此，否则恢复出来是空壳）；
#   5. 比对关键表行数与 hypertable 数量 → 覆盖率 / RTO；
#   6. 落库 ops.dr_restore_drill（守卫消费）→ 清理临时库与 dump。
#
# 退出码：0=ok；1=degraded（覆盖率不足）；2=fail（恢复过程出错）
set -uo pipefail

PG="${QHYC_PG_CONTAINER:-qhyc-timescaledb}"
DB="${DR_DB:-futures}"
PSQL="psql -U futures -d ${DB}"
MIN_COVERAGE="${DR_MIN_COVERAGE:-0.99}"
# 参与比对的关键表（覆盖 L1 行情层与 L2 后复权层）
KEY_TABLES="${DR_KEY_TABLES:-l1_mkt.bar_5m,l1_mkt.bar_15m,l2_adj.bar_5m_ba,l0_raw.minute_bar}"
TMPDB="dr_drill_$(date +%s)"
IN_CONTAINER="/tmp/${TMPDB}.dump"
HOST_DUMP="/home/ubuntu/qhyc_work/backup/drill/${TMPDB}.dump"
T0=$(date +%s)

mkdir -p "$(dirname "$HOST_DUMP")"

log() { echo "[dr_drill $(date -Is)] $*"; }

cleanup() {
    docker exec "$PG" dropdb -U futures --if-exists "$TMPDB" >/dev/null 2>&1
    docker exec "$PG" rm -f "$IN_CONTAINER" >/dev/null 2>&1
    rm -f "$HOST_DUMP"
}
trap cleanup EXIT

# ---------- 1. 空间预检 ----------
DB_BYTES=$(docker exec "$PG" psql -U futures -d "$DB" -Atc \
    "SELECT pg_database_size(current_database())")
FREE_BYTES=$(df -B1 --output=avail / | tail -1)
# dump（压缩后约 0.25×库）+ 恢复出来的库（约 1.0×库）+ 余量（0.25×库）
NEED=$((DB_BYTES * 3 / 2))
if [ "$FREE_BYTES" -lt "$NEED" ]; then
    log "ABORT: 空间不足 need=${NEED}B free=${FREE_BYTES}B"
    docker exec "$PG" $PSQL -q -c \
        "INSERT INTO ops.dr_restore_drill (target, status, detail)
         VALUES ('${KEY_TABLES}', 'fail', '空间不足，未执行恢复演练')" >/dev/null 2>&1
    exit 2
fi

# ---------- 2. 全量 dump ----------
log "dump 开始 …（低优先级，避免与交易时段数据管线抢 IO）"
docker exec "$PG" nice -n 10 ionice -c2 -n7 pg_dump -U futures -Fc -d "$DB" -f "$IN_CONTAINER" \
    >/tmp/dr_drill_dump.log 2>&1
if [ $? -ne 0 ]; then
    log "dump 失败"
    docker exec "$PG" $PSQL -q -c \
        "INSERT INTO ops.dr_restore_drill (target, status, detail)
         VALUES ('${KEY_TABLES}', 'fail', 'pg_dump 失败')" >/dev/null 2>&1
    exit 2
fi
DUMP_BYTES=$(docker exec "$PG" stat -c %s "$IN_CONTAINER" 2>/dev/null || echo 0)
log "dump 完成 ${DUMP_BYTES}B"

# ---------- 3. 建临时库 ----------
docker exec "$PG" dropdb -U futures --if-exists "$TMPDB" >/dev/null 2>&1
docker exec "$PG" createdb -U futures "$TMPDB" >/dev/null 2>&1
docker exec "$PG" psql -U futures -d "$TMPDB" -q -c "CREATE EXTENSION IF NOT EXISTS timescaledb;" \
    >/dev/null 2>&1

# ---------- 4. 官方恢复流程 ----------
docker exec "$PG" psql -U futures -d "$TMPDB" -Atc "SELECT timescaledb_pre_restore();" \
    >/dev/null 2>&1
docker exec "$PG" nice -n 10 ionice -c2 -n7 pg_restore -U futures -d "$TMPDB" "$IN_CONTAINER" \
    >/tmp/dr_drill_restore.log 2>&1
RESTORE_RC=$?
docker exec "$PG" psql -U futures -d "$TMPDB" -Atc "SELECT timescaledb_post_restore();" \
    >/dev/null 2>&1

# ---------- 5. 比对 ----------
SRC_ROWS=0; DST_ROWS=0
DETAIL=""
for t in ${KEY_TABLES//,/ }; do
    s=$(docker exec "$PG" psql -U futures -d "$DB" -Atc "SELECT count(*) FROM ${t}" 2>/dev/null | tr -d '[:space:]')
    d=$(docker exec "$PG" psql -U futures -d "$TMPDB" -Atc "SELECT count(*) FROM ${t}" 2>/dev/null | tr -d '[:space:]')
    [ -z "$s" ] && s=0; [ -z "$d" ] && d=0
    SRC_ROWS=$((SRC_ROWS + s)); DST_ROWS=$((DST_ROWS + d))
    DETAIL="${DETAIL}${t}:${s}->${d}; "
done
HT_SRC=$(docker exec "$PG" psql -U futures -d "$DB" -Atc "SELECT count(*) FROM timescaledb_information.hypertables" | tr -d '[:space:]')
HT_DST=$(docker exec "$PG" psql -U futures -d "$TMPDB" -Atc "SELECT count(*) FROM timescaledb_information.hypertables" | tr -d '[:space:]')
[ -z "$HT_SRC" ] && HT_SRC=0; [ -z "$HT_DST" ] && HT_DST=0

COV=$(awk -v s="$SRC_ROWS" -v d="$DST_ROWS" 'BEGIN{ if (s>0) printf "%.4f", d/s; else print "0" }')
ELAPSED=$(( $(date +%s) - T0 ))

if [ "$RESTORE_RC" -ne 0 ] || [ "${HT_DST:-0}" -eq 0 ]; then
    STATUS=fail
elif awk -v c="$COV" -v m="$MIN_COVERAGE" 'BEGIN{ exit !(c+0 < m+0) }'; then
    STATUS=degraded
else
    STATUS=ok
fi

docker exec "$PG" $PSQL -q -c \
    "INSERT INTO ops.dr_restore_drill
       (target, src_rows, restored_rows, coverage, hypertables_src, hypertables_dst,
        elapsed_s, dump_bytes, status, detail)
     VALUES ('${KEY_TABLES}', ${SRC_ROWS}, ${DST_ROWS}, ${COV}, ${HT_SRC}, ${HT_DST},
             ${ELAPSED}, ${DUMP_BYTES}, '${STATUS}',
             'restore_rc=${RESTORE_RC}; ${DETAIL}')" >/dev/null 2>&1

log "结果 status=${STATUS} coverage=${COV} 行 ${SRC_ROWS}->${DST_ROWS} hypertable ${HT_SRC}->${HT_DST} 耗时 ${ELAPSED}s"

case "$STATUS" in
    ok)       exit 0 ;;
    degraded) exit 1 ;;
    *)        exit 2 ;;
esac
