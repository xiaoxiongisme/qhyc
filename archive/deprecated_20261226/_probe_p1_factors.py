#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1 前置探针：6 个待评估 enabled B 类因子的分布/方向/覆盖/防前视（只读）。

P0 已评估 basis_rate_z（carry，失败）；P1 评估其余 6 个 enabled B 类因子。
inventory_z / structure_slope_z 因覆盖不足被平台禁用 -> 排除（纪律6）。
关键复用 P0 教训（探针 Q1）：available_at==trade_date，未编码发布延迟 ->
P1 评估须显式 shift(lag) + lag 稳健性，不依赖 available_at 对齐。

方向：用平台 factor_registry.default_weight 的**符号**作为外部经济先验方向
（非事后挑选），避免挑方向的选择偏差。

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

FACTORS = ["cross_rank_z", "member_ls_z", "member_net_z", "member_trend_z",
           "vol_concentration_z", "warehouse_receipt_z"]

engine = create_engine(get_settings().db_url, pool_size=4)
out = {"factors": {}, "main_intersection": {}}
mc = [s.symbol for s in get_settings().main_contracts]

with engine.connect() as c:
    # 平台权重符号（外部先验方向）
    reg = c.execute(text(
        "SELECT factor_id, default_weight::text, enabled FROM l2_adj.factor_registry "
        "WHERE factor_id = ANY(:fs)"
    ), {"fs": FACTORS}).all()
    weights = {r[0]: {"default_weight": r[1], "enabled": r[2]} for r in reg}

    for fid in FACTORS:
        rec = {"registry": weights.get(fid)}
        st = c.execute(text(
            "SELECT count(*), min(trade_date)::text, max(trade_date)::text, "
            "count(DISTINCT symbol), min(z_value)::text, max(z_value)::text, "
            "avg(z_value)::text, stddev(z_value)::text, count(z_value), "
            "count(raw_value), count(available_at) "
            "FROM l2_adj.factor_value WHERE factor_id=:f"
        ), {"f": fid}).one()
        rec["stat"] = {
            "rows": int(st[0]), "date_min": st[1], "date_max": st[2],
            "n_symbol": int(st[3]), "z_min": st[4], "z_max": st[5],
            "z_avg": st[6], "z_std": st[7], "n_z": int(st[8]),
            "n_raw": int(st[9]), "n_avail": int(st[10]),
        }
        lag = c.execute(text(
            "SELECT (available_at-trade_date)::text, count(*) FROM l2_adj.factor_value "
            "WHERE factor_id=:f GROUP BY 1 ORDER BY 1"
        ), {"f": fid}).all()
        rec["available_lag_dist"] = [[r[0], int(r[1])] for r in lag]
        syms = [r[0] for r in c.execute(text(
            "SELECT DISTINCT symbol FROM l2_adj.factor_value WHERE factor_id=:f"
        ), {"f": fid}).all()]
        rec["symbol"] = {"n": len(syms), "all_888": all(str(s).endswith("888") for s in syms),
                         "sample": sorted(syms)[:8]}
        rec["intersection_with_main"] = len(set(mc) & set(syms))
        # z 与 raw 是否单调（同日横截面 spearman，判断能否仅用 z 排序）
        daily = c.execute(text(
            "SELECT trade_date, count(z_value) AS nz, count(raw_value) AS nr, "
            "min(z_value)::text, max(z_value)::text "
            "FROM l2_adj.factor_value WHERE factor_id=:f AND trade_date='2026-09-25' "
            "GROUP BY trade_date"
        ), {"f": fid}).all()
        rec["one_day_2026_09_25"] = [str(list(r)) for r in daily]
        out["factors"][fid] = rec

json.dump(out, open("/tmp/probe_p1_factors.json", "w"),
          ensure_ascii=False, indent=1, default=str)
engine.dispose()
print(json.dumps(out, ensure_ascii=False, indent=1, default=str), flush=True)
print("\nsaved /tmp/probe_p1_factors.json", flush=True)
