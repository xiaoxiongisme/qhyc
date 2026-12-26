# -*- coding: utf-8 -*-
"""DCE 会员持仓排名 —— 东方财富备用源（CL-20261226-22，用户拍板选项 1）。

定位：**仅次于大商所官方 Scrapling 主源的正式自动备用源**，新浪单合约通道为其后
的最后一道兜底。源顺序：官方 Scrapling → 东方财富 → 新浪（见 rank_position._run_dce）。

信息层级与口径实证（非一手转载，B 级发布方，须靠硬门与逐值对拍约束）：
- 接口：东方财富数据中心 ``RPT_FUTU_DAILYPOSITION``（免 token，来源标注 Choice 数据，
  ``TRADE_MARKET_CODE="069001007"`` 为大商所）。属交易所官方数据的**二手转载**，
  不得单独等同于 A 级官网原文；每日触发时按下方三道硬门校验后才写库。
- 逐值对拍实证（2026-12-26，L1）：将东财原始行做「剥（代客）→ 三表按名次 1~20 横向
  拼接（与官方 parse_rank_zip 同规则）→ long_chg/short_chg 的 None 规整为 0 →
  过同一 is_blocked_symbol 封禁过滤」后，2026-12-22 / 12-23 / 12-24 连续三日
  与官方入库行在 1800 个 (symbol, member) 键上 rank/long_pos/long_chg/short_pos/
  short_chg/vol_pos 六列 **1800/1800 全等（三日累计 5400/5400）**。
- 合约范围：东财接口返回 99 合约，官方入库为 90 合约，差出的 9 个合约
  （B2702..B2706/BZ2702/CS2703/CS2705/CS2707）全部是 ``is_blocked_symbol=True``
  的封禁品种合约，经同一过滤函数后合约集合完全一致。

防污染纪律（任一不过立即拒写，宁可留缺口交新浪/告警）：
1. 门 0a 日期纯净：返回行的 ``TRADE_DATE[:10]`` 必须 100% 等于目标交易日（防跨日/串日）。
2. 门 0b 跨日敏感：抽前 3 个双方都有数据的合约，与库内前一 DCE 交易日的东财快照签名
   对比，若完全相同说明接口忽略 date 参数恒返快照 → 拒写。
3. 门 1 覆盖规模：品种数 ≥ ceil(近期中位数 expected × 0.9)，且合约数/行数达底线。
4. **只补库内缺失合约**（与新浪补数同纪律，不删不改已有官方行），统一 ``version='v1.0'``
   并走 ``ON CONFLICT (trade_date,exchange,symbol,member,version) DO NOTHING``。
   这样即便目标合约已有官方行也绝不双写，杜绝 summary ``SUM(rank<=N)`` 因双版本/双行翻倍。
"""
from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.db import get_engine
from app.ingest.blocked_varieties import is_blocked_symbol
from app.ingest.dce_scrapling import clean_member
from app.models import MemberPositionRank

SRC_TAG = "eastmoney:RPT_FUTU_DAILYPOSITION"
VERSION = "v1.0"
EXCHANGE = "DCE"
TABLE = "l0_raw.member_position_rank"
EM_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
DCE_MARKET_CODE = "069001007"

_MIN_CONTRACTS_FLOOR = 50
_MIN_ROWS_FLOOR = 800


def _int_or_none(v) -> int | None:
    if v is None or v == "":
        return None
    return int(v)


def transform_em_rows(em_rows: list[dict], trade_date: dt.date) -> tuple[list[dict], int]:
    """东财原始行 → 与官方 ``parse_rank_zip`` 完全同构的标准行。

    返回 ``(rows, foreign_date_rows)``：``foreign_date_rows`` 为 TRADE_DATE 不属于
    目标交易日的行数（供门 0a 判拒）。非目标日期的行绝不进入输出。
    """
    iso = trade_date.isoformat()
    t_by_c: dict[str, dict[str, dict[int, tuple]]] = defaultdict(
        lambda: {"vol": {}, "long": {}, "short": {}})
    foreign = 0
    for r in em_rows:
        if str(r.get("TRADE_DATE") or "")[:10] != iso:
            foreign += 1
            continue
        c = str(r.get("SECURITY_CODE") or "").upper().strip()
        if not c or is_blocked_symbol(c):
            continue
        m = clean_member(str(r.get("MEMBER_NAME_ABBR") or ""))
        if not m:
            continue
        for key, rk_col, val_col, chg_col in (
            ("long", "LP_RANK", "LONG_POSITION", "LP_CHANGE"),
            ("short", "SP_RANK", "SHORT_POSITION", "SP_CHANGE"),
            ("vol", "VOLUME_RANK", "VOLUME", "VOLUME_CHANGE"),
        ):
            try:
                rk = int(r.get(rk_col) or 9999)
            except (TypeError, ValueError):
                continue
            if 1 <= rk <= 20:
                chg = _int_or_none(r.get(chg_col))
                t_by_c[c][key][rk] = (
                    m,
                    _int_or_none(r.get(val_col)),
                    0 if chg is None else chg,
                )

    out: list[dict] = []
    for c in sorted(t_by_c):
        t = t_by_c[c]
        by_member: dict[str, dict] = {}
        for rk in sorted(set(t["vol"]) | set(t["long"]) | set(t["short"])):
            l, s, v = t["long"].get(rk), t["short"].get(rk), t["vol"].get(rk)
            member = (l or s or v or ("", None, None))[0]
            if not member:
                continue
            row = {
                "trade_date": iso,
                "exchange": EXCHANGE,
                "symbol": c,
                "member": member,
                "rank": rk,
                "long_pos": l[1] if l else None,
                "long_chg": l[2] if l else None,
                "short_pos": s[1] if s else None,
                "short_chg": s[2] if s else None,
                "vol_pos": v[1] if v else None,
                "src": SRC_TAG,
                "version": VERSION,
            }
            if member in by_member:  # 与官方 parse_rank_zip 一致：同名补 None 不重复计数
                old = by_member[member]
                for k in ("long_pos", "long_chg", "short_pos", "short_chg", "vol_pos"):
                    if old.get(k) is None:
                        old[k] = row[k]
                continue
            by_member[member] = row
        out.extend(by_member.values())
    return out, foreign


def fetch_em_raw(trade_date: dt.date, *, timeout: int = 30, http_get=None) -> list[dict]:
    """分页取回东方财富指定交易日 DCE 排名原始行（纯网络，不写库）。"""
    if http_get is None:
        import requests
        http_get = requests.get
    params = {
        "reportName": "RPT_FUTU_DAILYPOSITION",
        "columns": "ALL",
        "filter": f'(TRADE_DATE=\'{trade_date.isoformat()}\')(TRADE_MARKET_CODE="{DCE_MARKET_CODE}")',
        "pageNumber": 1,
        "pageSize": 500,
        "source": "SECURITIES",
        "client": "WEB",
    }
    resp = http_get(EM_URL, params=params, timeout=timeout)
    resp.raise_for_status()
    payload = resp.json()
    result = payload.get("result")
    if not isinstance(result, dict) or not result.get("data"):
        return []
    rows = list(result["data"])
    pages = int(result.get("pages") or 1)
    for p in range(2, pages + 1):
        params["pageNumber"] = p
        r2 = http_get(EM_URL, params=params, timeout=timeout)
        r2.raise_for_status()
        res2 = (r2.json() or {}).get("result") or {}
        rows.extend(res2.get("data") or [])
    return rows


def _signature_by_contract(rows: list[dict]) -> dict[str, tuple]:
    """{合约: ((member, long_pos, short_pos, vol_pos) 按名次排序)} 用于跨日敏感判定。"""
    by_c: dict[str, list] = defaultdict(list)
    for r in rows:
        by_c[r["symbol"]].append(
            (r["member"], r["long_pos"], r["short_pos"], r["vol_pos"]))
    return {c: tuple(v) for c, v in by_c.items()}


def existing_symbols(trade_date: dt.date) -> set[str]:
    with get_engine().connect() as conn:
        return {r[0] for r in conn.execute(text(
            f"SELECT DISTINCT symbol FROM {TABLE} WHERE trade_date = :d AND exchange = :e"
        ), {"d": trade_date, "e": EXCHANGE}).fetchall()}


def _day_cov(trade_date: dt.date) -> dict:
    with get_engine().connect() as conn:
        r = conn.execute(text(
            "SELECT count(*), count(DISTINCT symbol), "
            "count(DISTINCT upper(regexp_replace(symbol, '[0-9]+$', ''))) "
            f"FROM {TABLE} WHERE trade_date = :d AND exchange = :e"
        ), {"d": trade_date, "e": EXCHANGE}).one()
    return {"rows": int(r[0]), "contracts": int(r[1]), "varieties": int(r[2])}


def backfill_missing_em(trade_date: dt.date, *, apply: bool = False,
                        timeout: int = 30, http_get=None) -> dict:
    """东财备用源补齐缺失合约。默认 dry-run（``apply=False``），绝不默认盲写。

    任何提前返回都保证 ``result['after']`` 存在（根治新浪通道 KeyError:'after' 同类隐患）。
    """
    from app.ingest import dce_sina

    try:
        before = _day_cov(trade_date)
    except Exception:
        before = {"rows": 0, "contracts": 0, "varieties": 0}
    result: dict = {
        "date": trade_date.isoformat(), "src": SRC_TAG, "ok": True, "reason": "",
        "gates": {}, "before": before, "after": before,
        "rows_parsed": 0, "varieties_parsed": 0, "contracts_parsed": 0,
        "missing": 0, "rows_to_write": 0, "written": 0,
    }

    try:
        expected = int(dce_sina.expected_varieties() or 0)
    except Exception:
        expected = 0
    min_var = max(1, math.ceil(expected * 0.9)) if expected else 15
    result["gates"]["expected_varieties"] = expected

    raw = fetch_em_raw(trade_date, timeout=timeout, http_get=http_get)
    rows, foreign = transform_em_rows(raw, trade_date)
    import re as _re
    varieties = {_re.sub(r"\d+$", "", r["symbol"]) for r in rows}
    contracts = {r["symbol"] for r in rows}
    result.update(rows_parsed=len(rows), varieties_parsed=len(varieties),
                  contracts_parsed=len(contracts))
    result["gates"]["date_purity"] = f"foreign_rows={foreign}/{len(raw)}"
    if foreign > 0:
        result["ok"] = False
        result["reason"] = f"门0a 未过：含 {foreign} 行非目标交易日数据，拒写"
        return result

    # 门 0b：跨日敏感性（若库内有前一交易日，同一合约快照签名必须与前一交易日不同）
    prev_d = None
    try:
        prev_d = dce_sina.prev_trade_date(trade_date)
    except Exception:
        prev_d = None
    if prev_d:
        try:
            prev_raw = fetch_em_raw(prev_d, timeout=timeout, http_get=http_get)
            prev_rows, _ = transform_em_rows(prev_raw, prev_d)
            sig_cur = _signature_by_contract(rows)
            sig_prev = _signature_by_contract(prev_rows)
            common = sorted(set(sig_cur) & set(sig_prev))[:5]
            if common:
                identical = sum(1 for c in common if sig_cur[c] == sig_prev[c])
                result["gates"]["date_sensitive"] = (
                    f"探针 {len(common)} 合约，与 {prev_d} 全同 {identical} 个")
                if identical == len(common):
                    result["ok"] = False
                    result["reason"] = (
                        f"门0b 未过：{len(common)} 个探针合约与 {prev_d} 数据完全相同，"
                        "疑似接口忽略日期参数，拒写")
                    return result
            else:
                result["gates"]["date_sensitive"] = f"skipped(与 {prev_d} 无共同合约)"
        except Exception as exc:
            result["gates"]["date_sensitive"] = f"probe_err {type(exc).__name__}"
            # 拿不到前一交易日快照时 fail-closed：无法证明日期敏感就不写
            result["ok"] = False
            result["reason"] = f"门0b 未过：前一日快照探针异常 {type(exc).__name__}: {exc}"
            return result
    else:
        result["gates"]["date_sensitive"] = "skipped(库内无前交易日)"

    scale_ok = (len(varieties) >= min_var
                and len(contracts) >= _MIN_CONTRACTS_FLOOR
                and len(rows) >= _MIN_ROWS_FLOOR)
    result["gates"]["scale"] = (
        f"{len(varieties)}品种(≥{min_var})/{len(contracts)}合约/"
        f"{len(rows)}行 → {'PASS' if scale_ok else 'FAIL'}")
    if not scale_ok:
        result["ok"] = False
        result["reason"] = f"门1 覆盖规模未过：{result['gates']['scale']}"
        return result

    have = existing_symbols(trade_date)
    missing_contracts = sorted(contracts - have)
    to_write = [r for r in rows if r["symbol"] in set(missing_contracts)]
    result["missing"] = len(missing_contracts)
    result["rows_to_write"] = len(to_write)

    if apply and to_write:
        eng = get_engine()
        written = 0
        with eng.begin() as conn:
            for i in range(0, len(to_write), 500):
                chunk = to_write[i:i + 500]
                stmt = pg_insert(MemberPositionRank).values(chunk)
                stmt = stmt.on_conflict_do_nothing(index_elements=[
                    "trade_date", "exchange", "symbol", "member", "version"])
                res = conn.execute(stmt)
                if res.rowcount and res.rowcount > 0:
                    written += int(res.rowcount)
        result["written"] = written
        result["after"] = _day_cov(trade_date)
    result["reason"] = f"OK missing_contracts={len(missing_contracts)} rows={len(to_write)}"
    return result
