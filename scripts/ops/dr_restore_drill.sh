#!/usr/bin/env bash
# CL-20261215-08 灾备可恢复性演练；CL-20261226-204 根因修复与仓内/task_runner 收编。
#
# 收编后单一真相 = 仓内 scripts/ops/dr_restore_drill.sh（宿主 crontab 经 task_runner.py 调用）。
# 仓外 /home/ubuntu/qhyc_work/scripts/dr_restore_drill.sh 仅为转发 shim（原脚本已备份退役），禁止再改外部副本。
#
# CL-20261226-204 四项根因修复（不放宽任何判定阈值）：
#  1) 空间预检拆成两个真实文件系统分别核验：dump 落在容器 TMP_DIR（overlay 根盘），恢复库 TMPDB
#     落在 PGDATA_DIR（/dev/vdb 数据盘）。旧版只测宿主 `/` 却拿 1.5×DB_BYTES 一笔算总账，与 12-25
#     数据盘迁移拓扑脱节（DB-1 回收后旧预检又会因库变小而误放行为隐性假绿）。
#  2) 覆盖率改按「每张关键表最小覆盖率 min_cov」判定（旧版四表加总 coverage 会掩盖小表丢行：
#     如 bar_15m 丢 20% 仅拉低总覆盖率约 0.4%）；并要求 hypertables_dst == hypertables_src（旧版只查 >0）。
#  3) timescaledb_pre_restore()/post_restore() 返回值与退出码、psql 查询 rc、记录 INSERT 的
#     ON_ERROR_STOP 退出码全部硬核验（旧版全部 >/dev/null 2>&1 吞错；SQL 报错被当成 0 行）。恢复失败时
#     把 pg_restore stderr 尾部写入 detail，不再盲查。所有字符串经 psql -v :'var' 绑定防引号注入。
#  4) 临时库名含 PID 防同秒碰撞；日志目录 mktemp 唯一化并在 cleanup 清理；trap 安装于 main 内，
#     纯函数 check_space / compute_status 可被单测 source 后直接调用（source 零副作用）。
#  5) 00:05 全量实测补丁：psql -c 不做 :'var' 变量插值（会报 syntax error at or near ":"），所有含
#     :'var' 的 INSERT 一律改走 stdin（printf | docker exec -i psql ... -v ...）；trap cleanup EXIT
#     引用的 TMPDB / IN_CONTAINER / LOG_DIR 必须放全局作用域（main 内 local 在 return 后销毁会导致
#     set -u 下 trap 报 unbound variable 而跳过 dropdb/rm 清理）。

set -uo pipefail

PG="${QHYC_PG_CONTAINER:-qhyc-timescaledb}"
DB="${DR_DB:-futures}"
MIN_COVERAGE="${DR_MIN_COVERAGE:-0.99}"
KEY_TABLES="${DR_KEY_TABLES:-l1_mkt.bar_5m,l1_mkt.bar_15m,l2_adj.bar_5m_ba,l0_raw.minute_bar}"
PGDATA_DIR="${DR_PGDATA_DIR:-/var/lib/postgresql/data}"
TMP_DIR="${DR_DUMP_DIR:-/tmp}"

# EXIT trap 在 main return 后才执行，以下三个清理目标变量必须为全局（禁止在 main 内 local）
TMPDB=""
IN_CONTAINER=""
LOG_DIR=""

log() { echo "[dr_drill $(date -Is)] $*"; }

# 纯函数：双文件系统空间预检。返回 0=通过(stdout 空)，1=读数非法，2=某文件系统空间不足
check_space() {
    local db="${1:-}" free_tmp="${2:-}" free_pg="${3:-}"
    if [[ ! "$db" =~ ^[0-9]+$ ]] || [[ ! "$free_tmp" =~ ^[0-9]+$ ]] || [[ ! "$free_pg" =~ ^[0-9]+$ ]]; then
        echo "空间预检读数非非负整数: db=${db} free_tmp=${free_tmp} free_pgdata=${free_pg}"
        return 1
    fi
    local dump_need=$(( db / 2 ))
    local restore_need=$(( db * 3 / 2 ))
    if [ "$free_tmp" -le "$dump_need" ]; then
        echo "容器临时盘(${TMP_DIR})空间不足: need=${dump_need}B free=${free_tmp}B"
        return 2
    fi
    if [ "$free_pg" -le "$restore_need" ]; then
        echo "PG数据盘(${PGDATA_DIR})空间不足: need=${restore_need}B free=${free_pg}B（拒绝降阈值防写满生产盘）"
        return 2
    fi
    echo ""
    return 0
}

# 纯函数：综合状态 ok / degraded / fail。degraded 返回给 main 映射退出码 1
compute_status() {
    local dump_rc="${1:-1}" pre_ok="${2:-0}" post_ok="${3:-0}" restore_rc="${4:-1}" query_err="${5:-1}"
    local ht_src="${6:-0}" ht_dst="${7:-0}" min_cov="${8:-0}" min_lim="${9:-0.99}"
    if [ "$dump_rc" != "0" ] || [ "$pre_ok" != "1" ] || [ "$post_ok" != "1" ] \
       || [ "$restore_rc" != "0" ] || [ "$query_err" != "0" ]; then
        echo "fail"; return 0
    fi
    if [ "$ht_src" -le 0 ] || [ "$ht_dst" -ne "$ht_src" ]; then
        echo "fail"; return 0
    fi
    if awk -v c="$min_cov" -v m="$min_lim" 'BEGIN{ exit !(c+0 < m+0) }'; then
        echo "degraded"; return 0
    fi
    echo "ok"
}

# 单次 psql 标量查询（开启 ON_ERROR_STOP）；调用方必须检查 rc 与非负整数格式
q_scalar() {
    local dbname="$1" sql="$2"
    docker exec "$PG" psql -U futures -d "$dbname" -v ON_ERROR_STOP=1 -Atc "$sql" 2>/dev/null
}

clean_err_tail() {
    local f="$1"
    [ -f "$f" ] || { echo ""; return 0; }
    tail -n 6 "$f" 2>/dev/null | tr '\n\r' '  ' | tr "'" ' ' | cut -c1-450
}

main() {
    local T0
    T0=$(date +%s)
    TMPDB="dr_drill_$(date +%s)_$$"
    IN_CONTAINER="${TMP_DIR%/}/${TMPDB}.dump"
    LOG_DIR=$(mktemp -d /tmp/dr_drill_logs.XXXXXX)

    cleanup() {
        if [ -n "${TMPDB:-}" ]; then
            docker exec "$PG" dropdb -U futures --if-exists "$TMPDB" >/dev/null 2>&1
        fi
        if [ -n "${IN_CONTAINER:-}" ]; then
            docker exec "$PG" rm -f "$IN_CONTAINER" >/dev/null 2>&1
        fi
        if [ -n "${LOG_DIR:-}" ] && [ -d "${LOG_DIR:-}" ]; then
            rm -rf "$LOG_DIR"
        fi
    }
    trap cleanup EXIT

    record_fail() {
        local msg="$1" irc
        # 注意：psql -c 不插值 :'var'，必须经 stdin 传入 SQL；stdin 模式语句必须以 ; 结尾
        printf '%s\n' "INSERT INTO ops.dr_restore_drill (target, status, detail) VALUES (:'tgt', 'fail', :'det');" | \
            docker exec -i "$PG" psql -U futures -d "$DB" -v ON_ERROR_STOP=1 -q \
                -v tgt="$KEY_TABLES" -v det="$msg" \
                >"$LOG_DIR/insert_fail.log" 2>&1
        irc=$?
        log "FAIL: ${msg} (insert_rc=${irc})"
        if [ "$irc" -ne 0 ]; then
            echo "[dr_drill] 严重：写入失败状态记录失败！$(clean_err_tail "$LOG_DIR/insert_fail.log")" >&2
        fi
        return 2
    }

    # 1) 双文件系统空间预检
    local DB_BYTES FREE_TMP FREE_PG SP_RC SP_MSG
    DB_BYTES=$(q_scalar "$DB" "SELECT pg_database_size(current_database())")
    if [ $? -ne 0 ]; then
        record_fail "读取源库 pg_database_size 失败（psql 非零退出）"
        return 2
    fi
    FREE_TMP=$(docker exec "$PG" df -B1 "$TMP_DIR" 2>/dev/null | awk 'END{print $4}')
    FREE_PG=$(docker exec "$PG" df -B1 "$PGDATA_DIR" 2>/dev/null | awk 'END{print $4}')
    SP_MSG=$(check_space "$DB_BYTES" "$FREE_TMP" "$FREE_PG")
    SP_RC=$?
    if [ "$SP_RC" -ne 0 ]; then
        record_fail "$SP_MSG"
        return 2
    fi
    log "空间预检通过 db_bytes=${DB_BYTES}B tmp_free=${FREE_TMP}B pgdata_free=${FREE_PG}B"

    # 2) 全量 dump（进容器内 TMP_DIR，写后由 cleanup 精确删除）
    log "dump 开始 …（低优先级 nice/ionice）"
    docker exec "$PG" nice -n 10 ionice -c2 -n7 pg_dump -U futures -Fc -d "$DB" -f "$IN_CONTAINER" \
        >"$LOG_DIR/dump.log" 2>&1
    local DUMP_RC=$?
    if [ "$DUMP_RC" -ne 0 ]; then
        record_fail "pg_dump 失败 rc=${DUMP_RC}: $(clean_err_tail "$LOG_DIR/dump.log")"
        return 2
    fi
    local DUMP_BYTES
    DUMP_BYTES=$(docker exec "$PG" stat -c %s "$IN_CONTAINER" 2>/dev/null || echo 0)
    [[ "$DUMP_BYTES" =~ ^[0-9]+$ ]] || DUMP_BYTES=0
    log "dump 完成 ${DUMP_BYTES}B"

    # 3) 建临时库 + 扩展（全部检查退出码）
    if ! docker exec "$PG" createdb -U futures "$TMPDB" >"$LOG_DIR/createdb.log" 2>&1; then
        record_fail "createdb 失败: $(clean_err_tail "$LOG_DIR/createdb.log")"
        return 2
    fi
    if ! docker exec "$PG" psql -U futures -d "$TMPDB" -v ON_ERROR_STOP=1 -q \
        -c "CREATE EXTENSION IF NOT EXISTS timescaledb;" >"$LOG_DIR/ext.log" 2>&1; then
        record_fail "临时库 CREATE EXTENSION timescaledb 失败: $(clean_err_tail "$LOG_DIR/ext.log")"
        return 2
    fi

    # 4) 官方恢复流程：pre_restore 不过则直接 fail 不进入 restore
    local PRE_OUT PRE_RC PRE_OK POST_OUT POST_RC POST_OK RESTORE_RC
    PRE_OUT=$(docker exec "$PG" psql -U futures -d "$TMPDB" -v ON_ERROR_STOP=1 -Atc \
        "SELECT timescaledb_pre_restore();" 2>"$LOG_DIR/pre.err")
    PRE_RC=$?
    PRE_OK=0
    if [ "$PRE_RC" -eq 0 ] && [ "$(echo "$PRE_OUT" | tr -d '[:space:]')" = "t" ]; then PRE_OK=1; fi
    if [ "$PRE_OK" -ne 1 ]; then
        record_fail "timescaledb_pre_restore 未返回 true (rc=${PRE_RC}, out=${PRE_OUT}): $(clean_err_tail "$LOG_DIR/pre.err")"
        return 2
    fi

    docker exec "$PG" nice -n 10 ionice -c2 -n7 pg_restore -U futures -d "$TMPDB" "$IN_CONTAINER" \
        >"$LOG_DIR/restore.log" 2>&1
    RESTORE_RC=$?

    POST_OUT=$(docker exec "$PG" psql -U futures -d "$TMPDB" -v ON_ERROR_STOP=1 -Atc \
        "SELECT timescaledb_post_restore();" 2>"$LOG_DIR/post.err")
    POST_RC=$?
    POST_OK=0
    if [ "$POST_RC" -eq 0 ] && [ "$(echo "$POST_OUT" | tr -d '[:space:]')" = "t" ]; then POST_OK=1; fi

    # 5) 逐表精确比对（最小覆盖率 + hypertable 数相等；查询报错记 QUERY_ERR=1 绝不默认 0 行）
    local SRC_ROWS=0 DST_ROWS=0 DETAIL="" QUERY_ERR=0 MIN_COV="1.0000" MIN_COV_NUM="1.0000"
    local t s d s_rc d_rc cov_t ht_src_raw ht_dst_raw HT_SRC HT_DST TOTAL_COV
    for t in ${KEY_TABLES//,/ }; do
        if [[ ! "$t" =~ ^[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+$ ]]; then
            QUERY_ERR=1
            DETAIL="${DETAIL}非法表名:${t}; "
            continue
        fi
        s=$(q_scalar "$DB" "SELECT count(*) FROM ${t}"); s_rc=$?
        d=$(q_scalar "$TMPDB" "SELECT count(*) FROM ${t}"); d_rc=$?
        if [ "$s_rc" -ne 0 ] || [ "$d_rc" -ne 0 ] || [[ ! "$s" =~ ^[0-9]+$ ]] || [[ ! "$d" =~ ^[0-9]+$ ]]; then
            QUERY_ERR=1
            s=0; d=0
            DETAIL="${DETAIL}${t}:COUNT查询失败(s_rc=${s_rc},d_rc=${d_rc}); "
        else
            cov_t=$(awk -v s="$s" -v d="$d" 'BEGIN{ if (s>0) printf "%.4f", d/s; else if (d==0) printf "1.0000"; else printf "0.0000" }')
            MIN_COV_NUM=$(awk -v m="$MIN_COV_NUM" -v c="$cov_t" 'BEGIN{ print (c<m ? c : m) }')
            DETAIL="${DETAIL}${t}:${s}->${d}(cov=${cov_t}); "
        fi
        SRC_ROWS=$((SRC_ROWS + s)); DST_ROWS=$((DST_ROWS + d))
    done
    MIN_COV=$(awk -v m="$MIN_COV_NUM" 'BEGIN{ printf "%.4f", m }')

    ht_src_raw=$(q_scalar "$DB" "SELECT count(*) FROM timescaledb_information.hypertables")
    local hts_rc=$?
    ht_dst_raw=$(q_scalar "$TMPDB" "SELECT count(*) FROM timescaledb_information.hypertables")
    local htd_rc=$?
    if [ "$hts_rc" -ne 0 ] || [ "$htd_rc" -ne 0 ] || [[ ! "$ht_src_raw" =~ ^[0-9]+$ ]] || [[ ! "$ht_dst_raw" =~ ^[0-9]+$ ]]; then
        QUERY_ERR=1
        HT_SRC=0; HT_DST=0
        DETAIL="${DETAIL}hypertables计数失败; "
    else
        HT_SRC="$ht_src_raw"; HT_DST="$ht_dst_raw"
    fi

    TOTAL_COV=$(awk -v s="$SRC_ROWS" -v d="$DST_ROWS" 'BEGIN{ if (s>0) printf "%.4f", d/s; else print "0.0000" }')
    local ELAPSED STATUS STATUS_INT
    ELAPSED=$(( $(date +%s) - T0 ))
    STATUS=$(compute_status "$DUMP_RC" "$PRE_OK" "$POST_OK" "$RESTORE_RC" "$QUERY_ERR" "$HT_SRC" "$HT_DST" "$MIN_COV" "$MIN_COVERAGE")

    local FULL_DETAIL INS_RC
    # CL-20261227-04：PRE_OK/POST_OK 是布尔成功标志（1=t），不是退出码；
    # 旧文案 rc(dump/pre/post/restore)=0/1/1/0 把 1 误读成「返回码 1 失败」。
    FULL_DETAIL="rc(dump/restore)=${DUMP_RC}/${RESTORE_RC}; pre_ok=${PRE_OK} post_ok=${POST_OK}; min_cov=${MIN_COV} total_cov=${TOTAL_COV} min_req=${MIN_COVERAGE}; ${DETAIL} restore_err_tail=$(clean_err_tail "$LOG_DIR/restore.log")"

    # psql :'var' 安全转义单引号，禁止注入或引号截断 SQL；必须走 stdin（-c 不插值）；写入失败必须非零退出
    local INS_SQL
    INS_SQL="INSERT INTO ops.dr_restore_drill
          (target, src_rows, restored_rows, coverage, hypertables_src, hypertables_dst,
           elapsed_s, dump_bytes, status, detail)
        VALUES (:'tgt', ${SRC_ROWS}, ${DST_ROWS}, ${MIN_COV}, ${HT_SRC}, ${HT_DST},
                ${ELAPSED}, ${DUMP_BYTES}, :'st', :'det');"
    printf '%s\n' "$INS_SQL" | docker exec -i "$PG" psql -U futures -d "$DB" -v ON_ERROR_STOP=1 -q \
        -v tgt="$KEY_TABLES" -v st="$STATUS" -v det="$FULL_DETAIL" >"$LOG_DIR/insert.log" 2>&1
    INS_RC=$?
    if [ "$INS_RC" -ne 0 ]; then
        echo "[dr_drill] 严重：写入演练结果记录失败 rc=${INS_RC}！$(clean_err_tail "$LOG_DIR/insert.log")" >&2
        return 2
    fi

    log "结果 status=${STATUS} min_cov=${MIN_COV} total_cov=${TOTAL_COV} 行 ${SRC_ROWS}->${DST_ROWS} hypertable ${HT_SRC}->${HT_DST} 耗时 ${ELAPSED}s"
    case "$STATUS" in
        ok)       STATUS_INT=0 ;;
        degraded) STATUS_INT=1 ;;
        *)        STATUS_INT=2 ;;
    esac
    return "$STATUS_INT"
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    main "$@"
    exit $?
fi
