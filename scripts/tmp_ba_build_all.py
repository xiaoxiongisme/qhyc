# -*- coding: utf-8 -*-
"""#8 后复权物化：全量 build 驱动（resumable / 断点续跑）。

对 4 个频率 x 全部 888 主连品种，逐 symbol 调
    CALL l2_adj.sp_build_l2_back_adjusted(freq, sym, false)
每个 symbol 单独提交事务。

已完成品种（meta.max_bucket 已覆盖当前源、price_shift 未变）会被过程内部判定为
incremental、插入 0 行、近乎瞬时，因此本脚本可安全重复调用 -> 实现断点续跑：
中途被杀后重跑，已完成品种几乎空转，未完成品种从全量重建。

运行方式（云端 qhyc-api 容器内，POSTGRES_* 环境变量齐备）：
    docker exec -d qhyc-api python /Docker/qhyc/scripts/tmp_ba_build_all.py
日志：容器内 /tmp/ba_build.log
"""
import os
import sys
import time
import datetime

sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn  # 容器内环境变量提供 POSTGRES_PASSWORD / POSTGRES_HOST

FREQS = ["min5", "min15", "min30", "min60"]
SRC = {
    "min5": "l1_mkt.bar_5m",
    "min15": "l1_mkt.bar_15m",
    "min30": "l1_mkt.bar_30m",
    "min60": "l1_mkt.bar_60m",
}
LOG = "/tmp/ba_build.log"


def log(msg):
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = "[%s] %s" % (ts, msg)
    with open(LOG, "a") as f:
        f.write(line + "\n")
    print(line, flush=True)


def main():
    conn = psycopg2.connect(**resolve_conn())
    cur = conn.cursor()
    log("START build_all  freqs=%s" % ",".join(FREQS))
    for freq in FREQS:
        log("=== %s: collecting symbols ===" % freq)
        cur.execute(
            "SELECT DISTINCT symbol FROM %s WHERE symbol ~ '^[A-Za-z]+888$' ORDER BY symbol"
            % SRC[freq]
        )
        syms = [r[0] for r in cur.fetchall()]
        n = len(syms)
        log("=== %s: %d symbols ===" % (freq, n))
        done = 0
        skipped = 0
        t0 = time.time()
        for i, sym in enumerate(syms, 1):
            try:
                cur.execute(
                    "CALL l2_adj.sp_build_l2_back_adjusted(%s,%s,false)",
                    (freq, sym),
                )
                conn.commit()
                done += 1
            except Exception as e:  # 单品种失败不影响整体，记录后继续
                conn.rollback()
                log("  !! %s %s ERROR: %s" % (freq, sym, e))
                continue
            if i % 10 == 0 or i == n:
                el = time.time() - t0
                log(
                    "  %s %d/%d (last=%s) elapsed=%.0fs ~%.1fs/sym done=%d"
                    % (freq, i, n, sym, el, el / i, done)
                )
        log(
            "=== %s DONE: %d/%d symbols in %.0fs ==="
            % (freq, done, n, time.time() - t0)
        )
    log("ALL DONE")
    cur.close()
    conn.close()


if __name__ == "__main__":
    main()
