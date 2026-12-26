#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0 carry 翻案前置探针：防前视核验 + 方向定义 + 主连对齐（只读）。

纪律6：判可行前先看覆盖度；§12.7 硬护栏：必须用 available_at 对齐，禁止 report_date/trade_date。
本探针回答 4 个问题，避免拍脑袋定信号方向：
  Q1 factor_value 各 B 类因子的 available_at - trade_date 延迟分布（决定 as-of 对齐是否安全）；
  Q2 basis_rate_z 的 symbol 口径(是否888)、raw/z 分布、与主连的交集；
  Q3 basis_rate_z.raw_value 到底对应 spot_basis 的哪个字段（近月/主力基差率），
     以此确定 carry 多空方向的经济先验（贴水做多）；
  Q4 contract_daily 能否构造近远月期限结构（每 product/date 的合约数分布）。
临时脚本 _*.py（gitignore）。运行：docker exec -u root ... PYTHONPATH=/tmp/aeq python ...
"""
import json

from sqlalchemy import create_engine, text

# --- 2026-11-06 修：补仓库根到 sys.path，使 `python scripts/xxx.py` 可直接 import app.*
#     此前容器 Dockerfile 未设 PYTHONPATH、脚本自身也无引导 →
#     ModuleNotFoundError: No module named 'app'（tests/ 由根 conftest.py 兜底，不受影响）。
import sys
from pathlib import Path
sys.path.insert(0, str(next(p for p in Path(__file__).resolve().parents if (p / 'app').is_dir())))

from app.core.config import get_settings

engine = create_engine(get_settings().db_url, pool_size=4)
out = {}

with engine.connect() as c:
    # ---- Q1 available_at 延迟分布（B 类启用因子 + 参照）----
    fids = ["basis_rate_z", "warehouse_receipt_z", "member_net_z",
            "member_ls_z", "member_trend_z", "vol_concentration_z",
            "cross_rank_z", "spot_mom_z", "roll_yield_z"]
    lags = {}
    for fid in fids:
        try:
            rows = c.execute(text(
                "SELECT (available_at - trade_date) AS lag, count(*) "
                "FROM l2_adj.factor_value WHERE factor_id=:f "
                "GROUP BY 1 ORDER BY 1"
            ), {"f": fid}).all()
            lags[fid] = [[str(r[0]), int(r[1])] for r in rows]
        except Exception as e:
            lags[fid] = f"ERR:{type(e).__name__}:{e}"
    out["Q1_available_lag_dist"] = lags
    # available_at 空值检查
    try:
        nulls = c.execute(text(
            "SELECT count(*) FILTER (WHERE available_at IS NULL) AS n_null, count(*) AS tot "
            "FROM l2_adj.factor_value WHERE factor_id='basis_rate_z'"
        )).one()
        out["Q1_basis_available_at_null"] = {"n_null": int(nulls[0]), "total": int(nulls[1])}
    except Exception as e:
        out["Q1_basis_available_at_null"] = f"ERR:{e}"

    # ---- Q2 basis_rate_z symbol 口径 / 分布 / 样例 ----
    syms = [r[0] for r in c.execute(text(
        "SELECT DISTINCT symbol FROM l2_adj.factor_value "
        "WHERE factor_id='basis_rate_z' ORDER BY 1"
    )).all()]
    out["Q2_basis_symbols"] = {
        "n": len(syms), "sample": syms[:15],
        "all_888": all(str(s).endswith("888") for s in syms),
    }
    try:
        st = c.execute(text(
            "SELECT min(raw_value)::text, max(raw_value)::text, avg(raw_value)::text, "
            "stddev(raw_value)::text, min(z_value)::text, max(z_value)::text, "
            "avg(z_value)::text, count(*), count(raw_value), count(z_value), count(available_at) "
            "FROM l2_adj.factor_value WHERE factor_id='basis_rate_z'"
        )).one()
        out["Q2_basis_value_stat"] = {
            "raw_min": st[0], "raw_max": st[1], "raw_avg": st[2], "raw_std": st[3],
            "z_min": st[4], "z_max": st[5], "z_avg": st[6],
            "rows": int(st[7]), "n_raw": int(st[8]), "n_z": int(st[9]), "n_avail": int(st[10]),
        }
    except Exception as e:
        out["Q2_basis_value_stat"] = f"ERR:{e}"
    samp = c.execute(text(
        "SELECT trade_date, symbol, raw_value::text, z_value::text, available_at "
        "FROM l2_adj.factor_value WHERE factor_id='basis_rate_z' "
        "ORDER BY trade_date DESC LIMIT 8"
    )).all()
    out["Q2_basis_recent_sample"] = [str(list(r)) for r in samp]

    # 主连交集（底座 symbols = main_contracts，均 888 口径）
    mc = [s.symbol for s in get_settings().main_contracts]
    inter = set(mc) & set(syms)
    out["Q2_main_contract_intersection"] = {
        "n_main": len(mc), "n_factor": len(syms), "intersection": len(inter),
        "in_main_not_factor": sorted(set(mc) - set(syms))[:25],
        "in_factor_not_main": sorted(set(syms) - set(mc))[:25],
    }

    # ---- Q3 raw_value 对应 spot_basis 哪个字段 ----
    # 取同一天同一品种，对比 factor raw 与 spot_basis near/dom basis_rate
    try:
        d = c.execute(text(
            "SELECT max(trade_date) FROM l2_adj.factor_value WHERE factor_id='basis_rate_z'"
        )).scalar()
        pairs = c.execute(text(
            "SELECT f.symbol, f.raw_value::text, f.z_value::text, "
            "s.near_basis_rate::text, s.dom_basis_rate::text, "
            "s.near_basis::text, s.dom_basis::text, s.spot_price::text "
            "FROM l2_adj.factor_value f "
            "JOIN l0_raw.spot_basis s "
            "  ON s.report_date = f.trade_date "
            " AND s.symbol || '888' = f.symbol "
            "WHERE f.factor_id='basis_rate_z' AND f.trade_date=:d "
            "LIMIT 12"
        ), {"d": d}).all()
        out["Q3_factor_vs_spot_basis"] = {
            "on_date": str(d), "rows": [str(list(r)) for r in pairs],
            "note": "cols=[fv.symbol, fv.raw, fv.z, sb.near_rate, sb.dom_rate, sb.near_basis, sb.dom_basis, sb.spot]"
        }
    except Exception as e:
        out["Q3_factor_vs_spot_basis"] = f"ERR:{type(e).__name__}:{e}"

    # spot_basis 各品种覆盖率（每品种 report_date 数 / 是否连续）
    try:
        cov = c.execute(text(
            "SELECT symbol, count(*) AS n, min(report_date)::text, max(report_date)::text "
            "FROM l0_raw.spot_basis GROUP BY symbol ORDER BY n DESC LIMIT 12"
        )).all()
        out["Q3_spot_basis_top_coverage"] = [[str(x) for x in r] for r in cov]
        dist = c.execute(text(
            "SELECT min(dom_basis_rate)::text, max(dom_basis_rate)::text, "
            "avg(dom_basis_rate)::text, stddev(dom_basis_rate)::text, "
            "count(dom_basis_rate), count(*) FROM l0_raw.spot_basis"
        )).one()
        out["Q3_dom_basis_rate_stat"] = [str(x) for x in dist]
    except Exception as e:
        out["Q3_dom_basis_rate_stat"] = f"ERR:{e}"

    # ---- Q4 contract_daily 近远月可行性 ----
    try:
        rows = c.execute(text(
            "SELECT n, count(*) FROM ("
            "  SELECT product, trade_date, count(*) AS n FROM l0_raw.contract_daily "
            "  WHERE trade_date >= '2024-01-01' GROUP BY product, trade_date"
            ") t GROUP BY n ORDER BY n"
        )).all()
        out["Q4_contracts_per_product_date_dist"] = [[int(r[0]), int(r[1])] for r in rows]
        one = c.execute(text(
            "SELECT product, trade_date, count(*) AS n FROM l0_raw.contract_daily "
            "WHERE trade_date='2026-07-13' GROUP BY product, trade_date "
            "ORDER BY n DESC LIMIT 10"
        )).all()
        out["Q4_one_day_sample"] = [[str(x) for x in r] for r in one]
    except Exception as e:
        out["Q4_contracts_per_product_date_dist"] = f"ERR:{type(e).__name__}:{e}"

json.dump(out, open("/tmp/probe_p0_carry.json", "w"),
          ensure_ascii=False, indent=1, default=str)
engine.dispose()
print(json.dumps(out, ensure_ascii=False, indent=1, default=str), flush=True)
print("\nsaved /tmp/probe_p0_carry.json", flush=True)
