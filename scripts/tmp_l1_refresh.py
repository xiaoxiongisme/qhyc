# -*- coding: utf-8 -*-
import sys, time, traceback
sys.path.insert(0, "/app/scripts")
import psycopg2
from pgconn import resolve_conn

FREQS = [("min5", "bar_5m"), ("min15", "bar_15m"), ("min30", "bar_30m"), ("min60", "bar_60m")]
LOG = "/tmp/l1_refresh.log"
BACKFILL_FROM = "2026-09-01 00:00:00+08"   # covers the Oct gap + overlap; upsert idempotent

def mx(cur, tbl):
    cur.execute(f"SELECT max(bucket) FROM l1_mkt.{tbl}")
    return cur.fetchone()[0]
def mxba(cur, tbl):
    cur.execute(f"SELECT max(bucket) FROM l2_adj.{tbl}_ba")
    return cur.fetchone()[0]

def main():
    c = psycopg2.connect(**resolve_conn())
    c.autocommit = True
    cur = c.cursor()
    def log(s):
        line = f"[{time.strftime('%H:%M:%S')}] {s}"
        print(line, flush=True)
        with open(LOG, "a") as f:
            f.write(line + "\n"); f.flush()
    log("=== L1 backfill + ba catch-up START (cast-fixed, back-to-back) ===")
    for freq, tbl in FREQS:
        try:
            before = mx(cur, tbl)
            log(f"[{freq}] L1 {tbl} before={before}")
            # backfill recent window (fills Oct gap); upsert idempotent.
            # NOTE: sp_build_l1_from_minute lives in schema PUBLIC (not l2_adj)
            cur.execute(
                "CALL public.sp_build_l1_from_minute(%s::text, %s::timestamptz, NULL::timestamptz)",
                (freq, BACKFILL_FROM))
            after = mx(cur, tbl)
            log(f"[{freq}] L1 {tbl} after={after}")
            # ba catch-up IMMEDIATELY after, so it captures fresh L1 before synth can revert
            bba = mxba(cur, tbl)
            cur.execute("CALL l2_adj.sp_build_l2_back_adjusted(%s::text, NULL::text, false)", (freq,))
            aba = mxba(cur, tbl)
            log(f"[{freq}] ba {tbl}_ba before={bba} after={aba}")
        except Exception as e:
            log(f"[{freq}] ERROR: {repr(e)}")
            log(traceback.format_exc())
    log("=== ALL DONE ===")
    c.close()

if __name__ == "__main__":
    main()
