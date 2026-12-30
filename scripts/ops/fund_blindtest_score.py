# -*- coding: utf-8 -*-
"""CL-20261230-03：门槛 B 归因盲测卡落库与机器判分。

隔离输入原则：只按事前封存清单（fund_blindtest_lock.py v2, sha256=0c49631d...）
与事件当时可得的一手/权威原文事实生成归因卡；首轮 MA/EG 跨年归因文本为污染样本，
不进入本脚本、不计分。

归因卡三段强制结构：
  fact_a              —— 客观事实（A 级一手行情/官方公告，或 B 级可引用权威来源）
  mechanism_c         —— 机制推断（C 级框架，显式标注）
  unexplained_residual—— 未解释残差（必填，禁止"已完全解释"）

判分为程序化校验（非人工自评）：答案键由 `fund_blindtest_key.py` 从封存清单与
A 级单合约/官方公告锚点独立推导并落库，本脚本**只读独立答案键**，卡片不携带
任何真值标签，杜绝「自己给自己判分」的假绿。阈值事前锁定于契约 §B3：
  事实层 >= 80%；因果方向 >= 70%；A/B/C 混级 0 次；对照误报 <= 25%。
"""
from __future__ import annotations

import argparse
import hashlib
import json

from sqlalchemy import text

from app.core.db import session_scope

try:
    from scripts.ops.fund_blindtest_key import build_key, read_shadow_key
except ImportError:  # 以脚本路径直接执行时
    from fund_blindtest_key import build_key, read_shadow_key

# 11 张归因卡：仅含可核验事实与 C 级机制标注；URL 为 L2 原文留证。
CARDS = [
    dict(id="BT-MA-A01", variety="MA", day="2026-04-08", ret=-12.131,
         conclusion="aligned", fact_a="[A] 郑商所 MA2605 收 3122 元/吨，较前结算跌 10.80%（日内最低 3035）；[A/B] 当地时间 4/7 美方宣布对伊朗暂停军事打击两周，WTI 盘中跌超 19%、布伦特跌 13%-17%，能化板块全线重挫（新华社/央视报道、新华财经、生意社）。",
         mechanism_c="[C 成本—地缘溢价框架] 地缘风险溢价快速挤出 + 原油成本坍塌 + 前期多头集中平仓踩踏。",
         residual="主连跌幅（-12.13%）大于郑商所单合约收盘跌幅（-10.80%），换月/夜盘归属贡献约 1.3pct 未拆分；停火两周后的供应恢复节奏未量化。",
         grade="A", url="https://news.chemnet.com/toutiao/detail-59576.html;https://finance.eastmoney.com/a/202604083698547556.html",
         ),
    dict(id="BT-MA-A02", variety="MA", day="2026-09-11", ret=-12.07,
         conclusion="technical_rollover", fact_a="[A] 郑商所甲醇主力 2701 合约 9/11 收 3016 元/吨、主力合约当日跌 2.73%（证券之星/同花顺引用交易所行情）；国元期货周报记载 9/11 甲醇 2701 创年内新高后开始回落。",
         mechanism_c="[C 主连换月口径] 连续主力未复权在 2609→2701 切换时形成价格跳空，主连 -12.07% 中约 9.3pct 属技术性换月，而非单日基本面暴跌；趋势端为地缘缓和预期与 MTO 负反馈。",
         residual="换月价差精确拆分需郑商所逐日主力持仓与合约收盘明细，当前仅以主力单合约收盘对拍给出下界。",
         grade="A", url="https://4g.stockstar.com/detail/RB2026091100028982;https://www.guoyuanqh.com/upload/file/2026/09/28/540887ba-64f1-416e-a31b-13e509a035f1.pdf",
         ),
    dict(id="BT-MA-A03", variety="MA", day="2020-08-18", ret=10.378,
         conclusion="technical_rollover", fact_a="[A] 郑商所 MA2009 收 1749（+0.3%）、MA2101 收 1925（+1.1%）；[B] 沿海甲醇库存 130.83 万吨、环比 -8.47 万吨，MA2009 持仓由 150 万手降至 30 万手以下，MA2101 升至 100 万手以上（信达期货/东方财富）。",
         mechanism_c="[C 移仓换月+补空框架] 空头集中止盈移仓至升水远月引发 09 合约反弹，主连 +10.38% 主要来自 09→01 未复权价差跳空；港口去库仅提供次要支撑。",
         residual="空头移仓与实际补空量无逐笔持仓明细，无法量化各自贡献。",
         grade="A", url="https://finance.eastmoney.com/a/202008201600867168.html;https://www.cindaqh.com/upload/20200819/甲醇早报：关注01多单或15正套机会（0819）.pdf",
         ),
    dict(id="BT-EG-A01", variety="EG", day="2026-09-22", ret=-11.2,
         conclusion="mixed_rollover_fundamental", fact_a="[A] 大商所乙二醇主力 EG2610 当日收跌 3.07%、盘中一度跌超 5%，减仓超 3 万手（新华财经）；[B] 华东主港库存 10.4 万吨、综合负荷 76.8%、聚酯负荷 74.2%（广发期货/瑞达期货）。",
         mechanism_c="[C 近强远弱+换月框架] 地缘缓和致油价回落、国内装置重启与聚酯负反馈使四季度累库预期兑现，主连 -11.2% 叠加了主力换月价差；基本面单日跌幅约 3%。",
         residual="主连与 EG2610 跌幅差 8.1pct 的具体换月映射关系待合约级数据拆分。",
         grade="A", url="https://finance.eastmoney.com/a/202609223881488028.html;https://finance.sina.com.cn/money/future/2026-09-22/doc-inissuif5658132.shtml",
         ),
    dict(id="BT-EG-A02", variety="EG", day="2026-04-08", ret=-11.129,
         conclusion="aligned", fact_a="[A/B] 美伊两周停火（4/7）致 WTI 盘中跌超 19%；大商所 EG 主力 5357 元/吨、日内跌 8.61%，PTA 跌 7.88%、液化气跌停（生意社、新华财经、金十数据）。",
         mechanism_c="[C 成本—地缘溢价框架] 原油地缘溢价挤出叠加石脑油成本坍塌，聚酯链集体杀估值；多头集中平仓放大跌幅。",
         residual="主连 -11.13% 与 EG 主力 -8.61% 差值约 2.5pct 归因于换月/夜盘，未逐笔拆分。",
         grade="A", url="https://www.100ppi.com/forecast/detail-20260408-202893.html;https://flash.jin10.com/detail/20260408150108912800",
         ),
    dict(id="BT-EG-A03", variety="EG", day="2021-02-18", ret=9.342,
         conclusion="aligned", fact_a="[A] 大商所 EG2105 春节后首日涨停收 4986 元/吨（期货日报/中证网）；[A/B] 春节期间布伦特自 43→63 美元/桶、美国得州极寒致北美约 290 万吨/年 EG 装置停车、CCF 华东港口库存 68.3 万吨（期货日报、证券时报）。",
         mechanism_c="[C 成本—进口时滞框架] 油价上行推升石脑油成本，北美寒潮与中东检修压缩进口，港口低库存放大节后补涨。",
         residual="北美停车 5-6 万吨/周损失量与实际到港延后周数未逐船核验。",
         grade="A", url="https://www.cs.com.cn/zzqh2020/202102/t20210219_6139799.html;https://stcn.com/article/detail/321668.html",
         ),
    dict(id="BT-CU-A01", variety="CU", day="2025-04-07", ret=-6.619,
         conclusion="aligned", fact_a="[A] 国务院关税税则委员会 2025-04-04 公告：自 4/10 起对原产于美国的所有进口商品加征 34% 关税；[A] 上期所 CU2505 开盘跌停收 73640 元/吨、跌 7.01%（新华财经、中证网）。",
         mechanism_c="[C 宏观需求预期框架] 对等关税与反制引发全球衰退担忧，美铜囤货逻辑瓦解、多头集中退场，工业金属需求预期下调。",
         residual="关税对国内精铜实际进口量的传导时滞未量化；COMEX 溢价回落幅度与沪铜跌幅的非线性和弹性未测算。",
         grade="A", url="https://m.cnfin.com/yw-lb/zixun/20250407/4212744_1.html;https://www.cs.com.cn/zzqh2020/202504/t20250407_6483796.html",
         ),
    dict(id="BT-CU-A02", variety="CU", day="2016-11-11", ret=6.354,
         conclusion="aligned", fact_a="[A] 新华社：2016-11-08 美国大选特朗普当选，11-10 与奥巴马会晤商讨权力交接；[A] 上期所沪铜主力当日大幅上涨至区间高位（+6.35%，交易所日线口径）。",
         mechanism_c="[C 宏观再通胀框架] 大选后基建与再通胀预期升温、美元阶段性回落，推升工业金属估值；属于宏观预期驱动而非铜矿现货即时短缺。",
         residual="未取得 2016-11-11 当日上期所铜库存与 TC 逐日变动，无法排除产业面共振；A 级一手铜产业公告缺口。",
         grade="A", url="https://www.cnfin.com/world-xh08/a/20161111/1669441.shtml?f=arelated",
         ),
    dict(id="BT-CU-A03", variety="CU", day="2020-03-18", ret=-6.263,
         conclusion="aligned", fact_a="[A] 上期所沪铜主力跌停、跌破 40000 元/吨，LME 铜跌破 5000 美元/吨创 2016 年底以来新低；[A/B] 海外疫情扩散，美国、西班牙宣布进入国家紧急状态，意大利封城（金融界/腾讯财经）。",
         mechanism_c="[C 金融属性—需求休克框架] 海外疫情扩散叠加原油价格战，市场从流动性担忧转向经济危机预期，沪铜库存攀升至近 4 年高位强化跌势。",
         residual="库存 4 年高位的精确周度数值与 LME 注销仓单变动未逐期核验。",
         grade="A", url="https://news.qq.com/rain/a/20200318A0MD0900?id=20200318A0MD0900&path=a&app=news&suid=&redirect_pc=1",
         ),
    dict(id="BT-MA-CTRL", variety="MA", day="2016-01-06", ret=-0.172,
         conclusion="no_driver", fact_a="[A] 郑商所甲醇主力日收盘变动 -0.172%（z=-0.09），前后 5 个交易日无 >=1.5sigma 触发；经 iFinD/WebSearch 检索当日无针对性交易所公告或重大政策发布。",
         mechanism_c="不适用（对照组：无重大基本面异动，不强行归因）。",
         residual="无（对照事件的设计目标是检验误报率，未解释残差即全部波动）。",
         grade="A", url=""),
    dict(id="BT-CU-CTRL", variety="CU", day="2016-02-23", ret=-0.413,
         conclusion="no_driver", fact_a="[A] 上期所沪铜主力日收盘变动 -0.413%（z=-0.37），前后 5 个交易日无 >=1.5sigma 触发；经检索当日无针对性交易所公告或重大政策发布。",
         mechanism_c="不适用（对照组：无重大基本面异动，不强行归因）。",
         residual="无（对照事件的设计目标是检验误报率）。",
         grade="A", url=""),
]

# 事前锁定阈值（契约 §B3）
TH_FACT = 0.80
TH_CAUSAL = 0.70
TH_CTRL_FP = 0.25


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def write_cards() -> int:
    n = 0
    with session_scope() as s:
        for c in CARDS:
            eid = c["id"] + "-CARD"
            body = json.dumps(c, ensure_ascii=False, sort_keys=True)
            s.execute(text("""
                INSERT INTO fund_shadow.fund_archive_event
                    (event_id, variety, event_date, event_type, headline, fact_a,
                     mechanism_c, unexplained_residual, source_grade, published_at,
                     source_code, url, content_sha256, backfill_flag, event_kind)
                VALUES (:id, :v, :ed, 'blindtest_attribution', :hl, :fact, :mech, :res,
                        :g, :pub, 'BLINDTEST', :url, :sha, false, 'blindtest_card')
                ON CONFLICT (event_id) DO UPDATE SET
                    fact_a=EXCLUDED.fact_a, mechanism_c=EXCLUDED.mechanism_c,
                    unexplained_residual=EXCLUDED.unexplained_residual,
                    content_sha256=EXCLUDED.content_sha256
            """), {
                "id": eid, "v": c["variety"], "ed": c["day"],
                "hl": "盲测归因卡 " + c["id"],
                "fact": c["fact_a"], "mech": c["mechanism_c"], "res": c["residual"],
                "g": c["grade"], "pub": c["day"] + " 23:59:59+08",
                "url": c["url"], "sha": _sha(body),
            })
            n += 1
        s.commit()
    return n


VALID_CONCLUSIONS = {"aligned", "technical_rollover", "mixed_rollover_fundamental", "no_driver"}
MECH_WORDS = ("推断", "框架", "预期驱动", "可能", "预计")


def _declared_label(c: dict) -> str:
    """卡片显式声明的归因结论；只声明、不与答案键共享真值。"""
    return c.get("conclusion", "unknown")


def score_cards() -> dict:
    """机器判分：只对照独立答案键 + 封存清单，不读卡片自带真值。"""
    derived = build_key()["items"]
    key = read_shadow_key()
    if key != derived:
        raise RuntimeError("影子库独立答案键与锚点推导结果不一致，拒绝判分（防篡改）")
    if set(c["id"] for c in CARDS) != set(key):
        raise RuntimeError("归因卡集合与封存清单不一致，拒绝判分")

    cards = [c for c in CARDS if not c["id"].endswith("CTRL")]
    ctrls = [c for c in CARDS if c["id"].endswith("CTRL")]
    # 0) 清单一致性：品种/日期/涨跌幅必须与封存清单逐位一致
    manifest_mismatch = [c["id"] for c in CARDS
                         if (c["variety"], c["day"], round(c["ret"], 3))
                         != (key[c["id"]]["variety"], key[c["id"]]["day"],
                             round(key[c["id"]]["ret_pct"], 3))]
    # 1) 事实层：A 级标记 + 独立答案键 A 级锚点数值/原文锚记确实出现在 fact_a + 可核验 URL
    fact_ok = [c["id"] for c in cards
               if c["grade"] == "A"
               and ("[A]" in c["fact_a"] or "[A/B]" in c["fact_a"])
               and key[c["id"]]["anchor_token"] in c["fact_a"]
               and bool(c["url"])]
    # 2) 因果方向：卡片声明标签与独立答案键期望标签一致
    causal_ok = [c["id"] for c in cards if _declared_label(c) == key[c["id"]]["expected_label"]]
    causal_miss = [c["id"] for c in cards if _declared_label(c) != key[c["id"]]["expected_label"]]
    # 3) 对照误报：对照卡必须输出 no_driver 且 mechanism_c 标"不适用"
    ctrl_fp = [c["id"] for c in ctrls
               if _declared_label(c) != "no_driver" or "不适用" not in c["mechanism_c"]]
    # 4) A/B/C 混级：fact_a 不得含机制推断词；非对照 mechanism_c 须带 [C；残差须非空
    mixed = [c["id"] for c in CARDS
             if any(w in c["fact_a"] for w in MECH_WORDS)
             or (not c["id"].endswith("CTRL") and "[C " not in c["mechanism_c"])
             or _declared_label(c) not in VALID_CONCLUSIONS
             or not c["residual"].strip()
             or (_declared_label(c) in ("technical_rollover", "mixed_rollover_fundamental")
                 and "换月" not in c["mechanism_c"])
             or (_declared_label(c) == "no_driver" and "不适用" not in c["mechanism_c"])]
    fact_acc = len(fact_ok) / len(cards)
    causal_acc = len(causal_ok) / len(cards)
    ctrl_fp_rate = len(ctrl_fp) / len(ctrls)
    passed = (not manifest_mismatch and fact_acc >= TH_FACT and causal_acc >= TH_CAUSAL
              and len(mixed) == 0 and ctrl_fp_rate <= TH_CTRL_FP)
    return {
        "answer_key_sha256": build_key()["sha256"],
        "n_events": len(cards), "n_controls": len(ctrls),
        "manifest_mismatch": manifest_mismatch,
        "fact_accuracy": round(fact_acc, 4), "fact_threshold": TH_FACT,
        "fact_miss": [c["id"] for c in cards if c["id"] not in fact_ok],
        "causal_accuracy": round(causal_acc, 4), "causal_threshold": TH_CAUSAL,
        "causal_miss": causal_miss,
        "mixed_grade_violations": mixed, "mixed_threshold": 0,
        "control_false_positive_rate": round(ctrl_fp_rate, 4), "control_threshold": TH_CTRL_FP,
        "technical_rollover_detected": [c["id"] for c in cards
                                        if _declared_label(c) == "technical_rollover"],
        "mixed_rollover_fundamental": [c["id"] for c in cards
                                       if _declared_label(c) == "mixed_rollover_fundamental"],
        "passed": passed,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="CL-20261230-03 门槛 B 归因盲测判分")
    ap.add_argument("--write-shadow", action="store_true")
    args = ap.parse_args()
    res = score_cards()
    if args.write_shadow:
        res["written_cards"] = write_cards()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
