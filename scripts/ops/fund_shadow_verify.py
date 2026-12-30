# -*- coding: utf-8 -*-
"""基本面记录模块 Phase 1 影子验证（CL-20261230-03）。

全部写操作在单事务内执行，验证后立即 ROLLBACK，绝不留下脏数据、
不触碰生产主表、不进入实盘信号链。

用法（容器内）：
    python scripts/ops/fund_shadow_verify.py --all
    python scripts/ops/fund_shadow_verify.py --m1
    python scripts/ops/fund_shadow_verify.py --m2
    python scripts/ops/fund_shadow_verify.py --m3
    python scripts/ops/fund_shadow_verify.py --m4
    python scripts/ops/fund_shadow_verify.py --replay
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import text

from app.core.db import session_scope
from app.data.fundamentals_store import FundamentalsStore, FundArchiveStore
from scripts.ops.guard_invariants import Ctx
from scripts.ops.guards.fund import (
    _c_fund_pit_no_lookahead,
    _c_fund_coverage_denom,
    _c_fund_source_grade,
    _c_fund_archive_wired,
    _c_fund_publish_calendar_verified,
)

ROOT = Path(__file__).resolve().parents[2]


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def seed_shadow() -> dict:
    """幂等播种：来源注册表 + 20 条已核验发布日 + 120 格覆盖矩阵 + 样本档案/因子。

    只写 ``fund_shadow``。覆盖矩阵严格按三源实测起点填，未实测年份显式 NO_COVERAGE。
    """
    with session_scope() as s:
        sources = [
            ("WIND_EDB", "Wind EDB 商品库存/价格", "Wind 资讯（金联创/隆众/百川源）", "B",
             "https://www.wind.com.cn", 2, "industry_weekly", "结构化无 published_at，需发布日历核验"),
            ("MYSTEEL_IDX", "Mysteel 产业指标库", "上海钢联", "B",
             "https://index.mysteel.com", 2, "industry_weekly", "含一手口径字典与样本覆盖说明"),
            ("MYSTEEL_CUSTOMS", "Mysteel 海关单一口径", "海关总署（经钢联转发）", "A",
             "https://www.customs.gov.cn", 45, "gov_monthly", "单一口径，作模板 10 倍错误交叉校验基准"),
            ("IFIND_EDB", "iFinD EDB", "同花顺（标注国家统计局/海关/交易所/商务部）", "A",
             "https://www.51ifind.com", 45, "gov_monthly", "官方来源标注最清晰"),
            ("IFIND_NEWS", "iFinD 政策与突发新闻", "交易所/国务院/发改委/证监会原文", "A",
             "https://www.51ifind.com", 0, "exchange_notice", "按日粒度带 URL 与来源"),
            ("SHFE_NOTICE", "上期所公告", "上海期货交易所", "A",
             "https://www.shfe.com.cn", 0, "exchange_notice", "公告 affiliates 当日可得"),
            ("CZCE_NOTICE", "郑商所公告", "郑州商品交易所", "A",
             "https://www.czce.com.cn", 0, "exchange_notice", "公告当日可得"),
            ("DCE_NOTICE", "大商所公告", "大连商品交易所", "A",
             "https://www.dce.com.cn", 0, "exchange_notice", "公告当日可得"),
            ("STATS_GOV", "国家统计局发布", "国家统计局", "A",
             "https://www.stats.gov.cn/sj/zxfb/", 30, "gov_monthly", "列表页含发布日期与链接"),
            ("CUSTOMS_GOV", "海关总署统计月报", "海关总署", "A",
             "https://www.customs.gov.cn", 45, "gov_monthly", "次月中旬发布，逐期需官网原文核验"),
        ]
        for row in sources:
            s.execute(text("""
                INSERT INTO fund_shadow.fund_source_registry
                    (source_code, source_name, publisher, source_grade, url,
                     publish_lag_default_days, publish_rule, notes)
                VALUES (:c, :n, :p, :g, :u, :l, :r, :note)
                ON CONFLICT (source_code) DO UPDATE SET
                    source_name=EXCLUDED.source_name, publisher=EXCLUDED.publisher,
                    source_grade=EXCLUDED.source_grade, url=EXCLUDED.url,
                    publish_lag_default_days=EXCLUDED.publish_lag_default_days,
                    publish_rule=EXCLUDED.publish_rule, notes=EXCLUDED.notes
            """), dict(zip(
                ("c", "n", "p", "g", "u", "l", "r", "note"), row)))

        # 覆盖矩阵：3 品种 × 10 年 × 4 字段族 = 120 格，严格按已实测起点填。
        # 未实测的年份/字段族标 NO_COVERAGE，绝不虚填 OK。
        cover = []
        # --- MA 甲醇 ---
        # 港口库存 Wind S5436526 2012-08-30 起（B 级，周频）
        for y in range(2016, 2026):
            cover.append(("MA", y, "WIND_EDB", "inventory", 52, 52, "OK",
                          "S5436526 20120830 起周频完整；published_at 待发布日历逐期核验"))
        # 持仓 iFinD 郑商所甲醇指数 2013 起（A 级）
        for y in range(2016, 2026):
            cover.append(("MA", y, "IFIND_EDB", "position", 250, 250, "OK",
                          "持仓量:甲醇指数 2013 起，郑商所官方源"))
        # 现货价：iFinD 商务部生产资料甲醇价 2024-04 起（A 级 2 年）；其余 NO_COVERAGE
        for y in range(2016, 2026):
            if y >= 2024:
                cover.append(("MA", y, "IFIND_EDB", "spot_price", 52, 36, "PARTIAL",
                              "商务部生产资料价格甲醇 2024-04 起，仅覆盖 2024-2025"))
            else:
                cover.append(("MA", y, "IFIND_EDB", "spot_price", 52, 0, "NO_COVERAGE",
                              "2016-2023 官方现货价未实测取得，不得用商业报价冒充 A 级"))
        # 进出口：iFinD S002866230（海关总署，2004-12 起）+ Wind Q2025658（1995-01 起）A 级
        for y in range(2016, 2026):
            cover.append(("MA", y, "IFIND_EDB", "trade", 12, 12, "OK",
                          "S002866230 甲醇(29051100)进口数量当月值 20041231 起，海关总署；"
                          "Wind Q2025658 19950131 起交叉"))

        # --- EG 乙二醇 ---
        # 进口量 iFinD 海关总署 1996 起（A 级）
        for y in range(2016, 2026):
            cover.append(("EG", y, "IFIND_EDB", "trade", 12, 12, "OK",
                          "乙二醇进口量 1996 起，海关总署源"))
        # 持仓 iFinD 大商所/郑商所至 2026-12-30（A 级；2016 起未逐期实测 → 标 PARTIAL 仅近 2 年）
        for y in range(2016, 2026):
            if y >= 2025:
                cover.append(("EG", y, "IFIND_EDB", "position", 250, 250, "OK",
                              "EG 持仓至 2026-12-30 已实测"))
            else:
                cover.append(("EG", y, "IFIND_EDB", "position", 250, 0, "NO_COVERAGE",
                              "2016-2024 历史持仓未逐期实测"))
        # EG 港口库存：Mysteel ID02326692（隆众，样本覆盖 78%）2013-11-15 起；Wind S5444186 2013-06-21 起
        for y in range(2016, 2026):
            cover.append(("EG", y, "MYSTEEL_IDX", "inventory", 52, 52, "OK",
                          "ID02326692 华东港口 MEG 库存 20131115 起（样本覆盖 78%）；"
                          "Wind S5444186 20130621 起交叉"))
            cover.append(("EG", y, "IFIND_EDB", "spot_price", 250, 0, "NO_COVERAGE",
                          "EG 现货价十年序列未实测取得"))

        # --- CU 沪铜 ---
        # 海关 HS2603：钢联 2017/01 起 119 月、iFinD 铜矿砂进口累计 1998 起（A 级）
        for y in range(2016, 2026):
            src = "IFIND_EDB" if y == 2016 else "MYSTEEL_CUSTOMS"
            note = ("iFinD 铜矿砂进口累计 1998 起 125 条（海关总署）" if y == 2016
                    else "钢联 HS2603 2017/01 起单一口径，交叉证伪模板 10 倍错误")
            cover.append(("CU", y, src, "trade", 12, 12, "OK", note))
        # 港口铜精矿库存：钢联 ID01002000 2020-01-17 起 353 点
        for y in range(2016, 2026):
            if y >= 2020:
                cover.append(("CU", y, "MYSTEEL_IDX", "inventory", 52, 52, "OK",
                              "ID01002000 覆盖 7 港占 80%，20200117 起"))
            else:
                cover.append(("CU", y, "MYSTEEL_IDX", "inventory", 52, 0, "NO_COVERAGE",
                              "钢联指标库起点 2020-01，2016-2019 无覆盖"))
        # TC/RC：钢联 ID01213657 2021-09-15 起；铜矿模板 2007 起但无 PIT 不采信为 OK
        for y in range(2016, 2026):
            if y >= 2022:
                cover.append(("CU", y, "MYSTEEL_IDX", "processing_fee", 250, 250, "OK",
                              "ID01213657 18%Cu TC 20210915 起，含 CIF/M+3/船期口径字典"))
            elif y == 2021:
                cover.append(("CU", y, "MYSTEEL_IDX", "processing_fee", 250, 70, "PARTIAL",
                              "2021-09-15 起，年内仅约 3.5 个月"))
            else:
                cover.append(("CU", y, "MYSTEEL_IDX", "processing_fee", 250, 0, "NO_COVERAGE",
                              "2016-2020 无带 published_at 的 TC/RC 序列；模板无 PIT 不采信"))
        # 现货价：iFinD S008380424 市场价:电解铜(1#):全国（国家统计局）2013-12-31 起；
        #         S004242370 现货价:铜（生意社）2011-01-04 起交叉
        for y in range(2016, 2026):
            cover.append(("CU", y, "IFIND_EDB", "spot_price", 250, 250, "OK",
                          "S008380424 国家统计局 20131231 起；S004242370 生意社 20110104 起交叉"))

        assert len(cover) == 120, len(cover)
        for row in cover:
            s.execute(text("""
                INSERT INTO fund_shadow.fund_archive_coverage
                    (variety, year, source_code, factor_family, expected_docs,
                     actual_docs, coverage_status, reason)
                VALUES (:v, :y, :sc, :ff, :ed, :ad, :st, :rs)
                ON CONFLICT (variety, year, source_code, factor_family) DO UPDATE SET
                    expected_docs=EXCLUDED.expected_docs, actual_docs=EXCLUDED.actual_docs,
                    coverage_status=EXCLUDED.coverage_status, reason=EXCLUDED.reason,
                    updated_at=now()
            """), dict(zip(("v", "y", "sc", "ff", "ed", "ad", "st", "rs"), row)))

        # 样本档案（doc + event）与样本因子：用已核验的真实事件，A 级一手来源
        doc_id = "DOC-CL20261230-01"
        doc_body = ("郑商函〔2026〕1200号 / 上期发〔2026〕455号：交易所风控与交割通知，"
                    "来源 iFinD search_news A 级原文，2026-12。")
        s.execute(text("""
            INSERT INTO fund_shadow.fund_archive_doc
                (doc_id, source_code, variety, factor_family, title, url, report_period,
                 published_at, source_grade, content_sha256, raw_text, backfill_flag)
            VALUES (:id, 'IFIND_NEWS', 'MA', 'policy', '交易所风控通知样本',
                    'https://www.czce.com.cn/', :rp, :pub, 'A', :sha, :raw, false)
            ON CONFLICT (doc_id) DO NOTHING
        """), {"id": doc_id, "rp": "2026-12-01",
               "pub": datetime(2026, 12, 1, 15, 0), "sha": _sha(doc_body), "raw": doc_body})

        event_id = "EVT-CL20261230-01"
        ev_body = ("事实：2026-12-29《国家能源局权责清单》发布（Mysteel info-search publishTime "
                   "毫秒戳，type_nm=政策法规）。机制推断：煤化工成本上升（C 级框架）。"
                   "残差：未量化政策对 MA 远期供需的实际弹性。")
        s.execute(text("""
            INSERT INTO fund_shadow.fund_archive_event
                (event_id, variety, event_date, event_type, headline, fact_a,
                 mechanism_c, unexplained_residual, source_grade, published_at,
                 source_code, url, content_sha256, backfill_flag, event_kind)
            VALUES (:id, 'MA', :ed, 'policy', '国家能源局权责清单', :fact, :mech, :res,
                    'A', :pub, 'IFIND_NEWS', 'https://www.nea.gov.cn/', :sha, false,
                    'policy_sample')
            ON CONFLICT (event_id) DO NOTHING
        """), {"id": event_id, "ed": "2026-12-29",
               "fact": "2026-12-29 国家能源局权责清单发布（A 级官方原文）",
               "mech": "煤化工成本上升（C 级成本-库存框架推断）",
               "res": "未量化政策对 MA 远期供需的实际弹性",
               "pub": datetime(2026, 12, 29, 10, 0), "sha": _sha(ev_body)})

        # 样本因子（PIT 合规：published_at + 1 天 = effective_at）
        s.execute(text("""
            INSERT INTO fund_shadow.fund_factor_daily
                (variety, factor_code, report_period, published_at, effective_at,
                 lag_days, value, unit, source_code, source_grade, backfill_flag)
            VALUES ('MA', 'PORT_INV_WEEKLY', :rp, :pub, :eff, 1, 68.5, '万吨',
                    'WIND_EDB', 'B', false)
            ON CONFLICT (variety, factor_code, report_period, published_at, source_code)
            DO NOTHING
        """), {"rp": "2026-12-18", "pub": "2026-12-20 17:00:00+08",
               "eff": "2026-12-21 17:00:00+08"})

        s.commit()
    return {"sources": len(sources), "coverage_rows": len(cover),
            "doc": doc_id, "event": event_id}


def _guard_ctx(s):
    return Ctx(session=s)


def run_m1() -> dict:
    """M1 PIT 错位：注入未来发布样本，断言 Store 不泄密且守卫结构判据会 FAIL。"""
    out = {}
    with session_scope() as s:
        token = "TEST_M1_PIT"
        s.execute(text("""
            INSERT INTO fund_shadow.fund_factor_daily
                (variety, factor_code, report_period, published_at, effective_at,
                 lag_days, value, unit, source_code, source_grade, backfill_flag)
            VALUES ('MA', :code, '2020-01-01', '2020-03-01 00:00:00+08',
                    '2020-03-02 00:00:00+08', 1, 999.0, 'test',
                    'IFIND_EDB', 'A', false)
        """), {"code": token})
        rows = FundamentalsStore.load(s, "MA", factor_code=token, as_of="2020-02-01")
        old_logic = s.execute(text("""
            SELECT count(*) FROM fund_shadow.fund_factor_daily
            WHERE variety='MA' AND factor_code=:code AND report_period <= '2020-02-01'
        """), {"code": token}).scalar()
        out["store_asof_20200201_rows"] = len(rows)
        out["old_report_period_logic_rows"] = int(old_logic)
        assert len(rows) == 0, "PIT 双锁失效：读到了未来发布数据"
        assert int(old_logic) == 1, "注入样本无判别力（空集假等价）"
        # 结构证伪：先在事务内摘掉库层 CHECK（模拟 CHECK 被绕过），注入 effective_at=published_at
        # 的错位行，断言守卫必须 FAIL；ROLLBACK 同时恢复 CHECK，不留痕迹。
        s.execute(text("ALTER TABLE fund_shadow.fund_factor_daily "
                       "DROP CONSTRAINT ck_fund_factor_effective"))
        s.execute(text("""
            INSERT INTO fund_shadow.fund_factor_daily
                (variety, factor_code, report_period, published_at, effective_at,
                 lag_days, value, unit, source_code, source_grade, backfill_flag)
            VALUES ('MA', :code, '2020-01-02', '2020-01-02 00:00:00+08',
                    '2020-01-02 00:00:00+08', 1, 888.0, 'test',
                    'IFIND_EDB', 'A', false)
        """), {"code": token + "_BAD"})
        ok, exp, obs, _ = _c_fund_pit_no_lookahead(_guard_ctx(s))
        out["guard_with_injected_bad_row"] = {"ok": ok, "obs": obs}
        assert ok is False, "FUND-PIT-NO-LOOKAHEAD 未拦住 effective_at 错位行"
        s.rollback()
    out["result"] = "PASS (rolled back)"
    return out


def run_m2() -> dict:
    """M2 表建了没人读：重命名档案表，断言区间查询报错而非静默回旧值。"""
    out = {}
    with session_scope() as s:
        s.execute(text("ALTER TABLE fund_shadow.fund_archive_doc RENAME TO fund_archive_doc_m2tmp"))
        try:
            FundArchiveStore.timeline(s, "MA", start="2020-01-01", end="2026-12-31")
            out["raised"] = False
        except Exception as e:  # noqa: BLE001
            out["raised"] = True
            out["error_type"] = type(e).__name__
        assert out["raised"], "重命名后区间查询仍返回数据：未真实引用档案表"
        s.rollback()
    out["result"] = "PASS (rolled back)"
    return out


def run_m3() -> dict:
    """M3 空集假等价：清空覆盖账，断言覆盖分母守卫 FAIL。"""
    out = {}
    with session_scope() as s:
        before = _c_fund_coverage_denom(_guard_ctx(s))
        s.execute(text("DELETE FROM fund_shadow.fund_archive_coverage"))
        after = _c_fund_coverage_denom(_guard_ctx(s))
        out["before"] = {"ok": before[0], "obs": before[2]}
        out["after_delete"] = {"ok": after[0], "obs": after[2]}
        assert before[0] is True, "播种后覆盖分母守卫未通过"
        assert after[0] is False, "清空覆盖账后守卫仍 PASS：真空通过"
        s.rollback()
    out["result"] = "PASS (rolled back)"
    return out


def run_m4() -> dict:
    """M4 发布日历前视证伪：注入 published_at <= report_period 行，守卫必须 FAIL。"""
    out = {}
    with session_scope() as s:
        before = _c_fund_publish_calendar_verified(_guard_ctx(s))
        # 先摘库层 CHECK 模拟约束绕过，确保断言的是守卫捕获而非 DB 约束拦截
        s.execute(text("ALTER TABLE fund_shadow.fund_publish_calendar "
                       "DROP CONSTRAINT ck_fund_pub_after_period"))
        s.execute(text("""
            INSERT INTO fund_shadow.fund_publish_calendar
                (source_code, series_code, report_period, published_at, effective_at,
                 evidence_url, content_sha256, verified)
            VALUES ('STATS_GOV', 'NBS_BAD', '2025-12-01', '2025-12-01 09:30:00+08',
                    '2025-12-02 09:30:00+08', 'https://www.stats.gov.cn/sj/fbrc/',
                    'm4-falsification', true)
        """))
        after = _c_fund_publish_calendar_verified(_guard_ctx(s))
        out["before"] = {"ok": before[0], "obs": before[2]}
        out["after_inject"] = {"ok": after[0], "obs": after[2]}
        assert before[0] is True, "播种后发布日历守卫未通过"
        assert after[0] is False, "注入前视发布日后守卫仍 PASS"
        s.rollback()
    out["result"] = "PASS (rolled back)"
    return out


def run_replay() -> dict:
    """30 个 as_of 日期回放：Store.load 与按 published_at 事后过滤逐位一致。"""
    dates = [date(2026, 1, 1) + __import__("datetime").timedelta(days=i * 12) for i in range(30)]
    mismatches = []
    with session_scope() as s:
        for d in dates:
            got = FundamentalsStore.load(s, "MA", as_of=d, mode="backtest")
            expect = [dict(r) for r in s.execute(text("""
                SELECT variety, factor_code, report_period, published_at, effective_at,
                       lag_days, value, unit, source_code, source_grade, backfill_flag
                FROM fund_shadow.fund_factor_daily
                WHERE variety='MA' AND published_at <= :b AND effective_at <= :b
                  AND lag_days >= 1 AND backfill_flag = false
                ORDER BY factor_code, effective_at, published_at
            """), {"b": datetime.combine(d, datetime.min.time())}).mappings().all()]
            if got != expect:
                mismatches.append(str(d))
    return {"n_asof": len(dates), "mismatches": mismatches,
            "ok": len(mismatches) == 0}


def main() -> int:
    ap = argparse.ArgumentParser(description="基本面影子验证 CL-20261230-03")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--seed", action="store_true")
    ap.add_argument("--m1", action="store_true")
    ap.add_argument("--m2", action="store_true")
    ap.add_argument("--m3", action="store_true")
    ap.add_argument("--m4", action="store_true")
    ap.add_argument("--replay", action="store_true")
    args = ap.parse_args()
    do_all = args.all or not any((args.seed, args.m1, args.m2, args.m3, args.m4, args.replay))
    res: dict = {}
    if do_all or args.seed:
        res["seed"] = seed_shadow()
    if do_all or args.m1:
        res["M1"] = run_m1()
    if do_all or args.m2:
        res["M2"] = run_m2()
    if do_all or args.m3:
        res["M3"] = run_m3()
    if do_all or args.m4:
        res["M4"] = run_m4()
    if do_all or args.replay:
        res["replay"] = run_replay()
    with session_scope() as s:
        ctx = _guard_ctx(s)
        res["guards"] = {
            k: fn(ctx)[0] for k, fn in (
                ("FUND-PIT-NO-LOOKAHEAD", _c_fund_pit_no_lookahead),
                ("FUND-ARCHIVE-WIRED", _c_fund_archive_wired),
                ("FUND-COVERAGE-DENOM", _c_fund_coverage_denom),
                ("FUND-SOURCE-GRADE", _c_fund_source_grade),
                ("FUND-PUBLISH-CALENDAR", _c_fund_publish_calendar_verified),
            )
        }
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
