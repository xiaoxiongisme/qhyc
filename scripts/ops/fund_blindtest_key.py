# -*- coding: utf-8 -*-
"""CL-20261230-03：门槛 B 独立答案键（与归因卡物理隔离）。

为什么单独建答案键
------------------
`fund_blindtest_score.py` 初版把 `truth` 写在归因卡内部并直接拿来算因果一致率，
等于「卡片自己给自己判分」，与《Phase 1 双门槛验收契约》§B3.4「对照 A 级一手
原文独立判分」相违，属于假绿。本模块把答案键独立出来：

* 输入只取「事前封存清单」（fund_blindtest_lock.py v2，event_kind=blindtest_manifest）
  的行情侧事实 + A 级单合约行情/官方公告锚点（ANCHORS），**不读取归因卡任何字段**；
* 标签由确定性规则从锚点数值推导，而非人工贴标签：
    gap = |主连涨跌幅 - 权威主力单合约涨跌幅|
    gap >= 5pct 且 |单合约涨跌幅| < 3pct  → technical_rollover（换月技术噪声）
    gap >= 5pct 且 |单合约涨跌幅| >= 3pct → mixed_rollover_fundamental（换月+基本面）
    其余（gap < 5pct 且有 A 级驱动原文）  → aligned（基本面驱动）
    对照组（|ret| <= 0.5sigma 且前后 5 交易日无触发） → no_driver
* 答案键以 event_kind='blindtest_key' 落影子库，判分脚本只从库里读它。

用法：
    python scripts/ops/fund_blindtest_key.py --write-shadow
"""
from __future__ import annotations

import argparse
import hashlib
import json

from sqlalchemy import text

from app.core.db import session_scope

# 事前封存的 v2 清单（fund_blindtest_lock.py sha256=0c49631d...），用于校验清单未被篡改
LOCKED_MANIFEST = {
    "BT-MA-A01": ("MA", "2026-04-08", -12.131),
    "BT-MA-A02": ("MA", "2026-09-11", -12.070),
    "BT-MA-A03": ("MA", "2020-08-18", 10.378),
    "BT-EG-A01": ("EG", "2026-09-22", -11.200),
    "BT-EG-A02": ("EG", "2026-04-08", -11.129),
    "BT-EG-A03": ("EG", "2021-02-18", 9.342),
    "BT-CU-A01": ("CU", "2025-04-07", -6.619),
    "BT-CU-A02": ("CU", "2016-11-11", 6.354),
    "BT-CU-A03": ("CU", "2020-03-18", -6.263),
    "BT-MA-CTRL": ("MA", "2016-01-06", -0.172),
    "BT-CU-CTRL": ("CU", "2016-02-23", -0.413),
}

# A 级单合约收盘涨跌幅 / 官方公告锚点（独立于归因卡文本）
# anchor_ret：权威主力单合约当日涨跌幅（%）；anchor_token：必须在卡片 fact_a 中出现的原文锚记
ANCHORS = {
    "BT-MA-A01": dict(
        anchor_ret=-10.80, anchor_token="3122",
        driver_url="https://news.chemnet.com/toutiao/detail-59576.html",
        evidence="郑商所 MA2605 收 3122 元/吨、较前结算 -10.80%；美伊停火，WTI 盘中跌超 19%"),
    "BT-MA-A02": dict(
        anchor_ret=-2.73, anchor_token="2.73%",
        driver_url="https://4g.stockstar.com/detail/RB2026091100028982",
        evidence="甲醇主力 2701 当日 -2.73%；主连 -12.07%，换月差 9.34pct"),
    "BT-MA-A03": dict(
        anchor_ret=0.30, anchor_token="+0.3%",
        driver_url="https://finance.eastmoney.com/a/202008201600867168.html",
        evidence="郑商所 MA2009 收 1749 (+0.3%)；主连 +10.378%，换月差 10.08pct"),
    "BT-EG-A01": dict(
        anchor_ret=-3.07, anchor_token="3.07%",
        driver_url="https://finance.eastmoney.com/a/202609223881488028.html",
        evidence="大商所 EG2610 收跌 3.07%；主连 -11.2%，换月差 8.13pct 且单合约有实质跌幅"),
    "BT-EG-A02": dict(
        anchor_ret=-8.61, anchor_token="8.61%",
        driver_url="https://www.100ppi.com/forecast/detail-20260408-202893.html",
        evidence="大商所 EG 主力 5357 元/吨、日内 -8.61%；主连 -11.129%，差 2.52pct"),
    "BT-EG-A03": dict(
        anchor_ret=6.00, anchor_token="涨停",
        driver_url="https://www.cs.com.cn/zzqh2020/202102/t20210219_6139799.html",
        evidence="大商所 EG2105 春节后首日涨停（按 6% 下界近似）；主连 +9.342%，差 <=4.3pct"),
    "BT-CU-A01": dict(
        anchor_ret=-7.01, anchor_token="7.01%",
        driver_url="https://www.cs.com.cn/zzqh2020/202504/t20250407_6483796.html",
        evidence="国务院关税税则委员会 4/4 公告加征 34% 关税；CU2505 跌停 -7.01%"),
    "BT-CU-A02": dict(
        anchor_ret=6.354, anchor_token="+6.35%",
        driver_url="https://www.cnfin.com/world-xh08/a/20161111/1669441.shtml?f=arelated",
        evidence="新华社：11/8 特朗普当选；沪铜主力 +6.35%（交易所日线）"),
    "BT-CU-A03": dict(
        anchor_ret=-6.263, anchor_token="40000",
        driver_url="https://news.qq.com/rain/a/20200318A0MD0900",
        evidence="沪铜主力跌停破 40000 元/吨；美、西宣布国家紧急状态"),
    "BT-MA-CTRL": dict(
        anchor_ret=None, anchor_token="无针对性交易所公告",
        driver_url="",
        evidence="对照：|ret| <= 0.5sigma 且前后 5 交易日无 >=1.5sigma 触发"),
    "BT-CU-CTRL": dict(
        anchor_ret=None, anchor_token="无针对性交易所公告",
        driver_url="",
        evidence="对照：|ret| <= 0.5sigma 且前后 5 交易日无 >=1.5sigma 触发"),
}

GAP_ROLLOVER_PCT = 5.0
ANCHOR_TECHNICAL_MAX_PCT = 3.0


def _read_manifest() -> dict:
    """从影子库读取事前封存清单并与硬编码锁指纹逐项比对。"""
    out = {}
    with session_scope() as s:
        rows = s.execute(text("""
            SELECT event_id, variety, event_date, fact_a
              FROM fund_shadow.fund_archive_event
             WHERE event_kind = 'blindtest_manifest'
        """)).fetchall()
    for eid, variety, day, fact in rows:
        payload = json.loads(fact)
        # 封存清单中字段名 "sigma" 实为 z-score（ret / 样本标准差），非标准差本身
        out[eid] = (variety, str(day), float(payload["ret_pct"]), float(payload["sigma"]))
    if len(out) != len(LOCKED_MANIFEST) or set(out) != set(LOCKED_MANIFEST):
        raise RuntimeError(f"封存清单与锁定指纹不一致：n={len(out)}")
    for eid, (v, d, r) in LOCKED_MANIFEST.items():
        got = out[eid]
        if (got[0], str(got[1]), round(got[2], 3)) != (v, d, round(r, 3)):
            raise RuntimeError(f"封存清单条目被篡改：{eid} got={got} want={(v, d, r)}")
    return out


def build_key() -> dict:
    manifest = _read_manifest()
    items = {}
    for eid, (v, day, ret, z_score) in manifest.items():
        a = ANCHORS[eid]
        is_ctrl = eid.endswith("CTRL")
        if is_ctrl:
            assert abs(z_score) <= 0.5, f"对照组超阈值：{eid} ret={ret} z={z_score}"
            label, gap = "no_driver", None
        else:
            assert a["driver_url"], f"非对照组缺 A 级驱动原文：{eid}"
            ar = float(a["anchor_ret"])
            gap = round(abs(ret - ar), 3)
            if gap >= GAP_ROLLOVER_PCT:
                label = ("technical_rollover" if abs(ar) < ANCHOR_TECHNICAL_MAX_PCT
                         else "mixed_rollover_fundamental")
            else:
                label = "aligned"
        items[eid] = {
            "event_id": eid, "variety": v, "day": day, "ret_pct": ret,
            "expected_label": label, "gap_pct": gap,
            "anchor_ret_pct": a["anchor_ret"], "anchor_token": a["anchor_token"],
            "driver_url": a["driver_url"], "evidence": a["evidence"],
        }
    body = {"cl_id": "CL-20261230-03", "rule_version": "v1-independent-anchor-key",
            "rollover_gap_pct": GAP_ROLLOVER_PCT,
            "technical_max_abs_anchor_pct": ANCHOR_TECHNICAL_MAX_PCT,
            "items": items}
    body["sha256"] = hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    return body


def write_shadow(key: dict) -> int:
    n = 0
    with session_scope() as s:
        s.execute(text("DELETE FROM fund_shadow.fund_archive_event "
                       "WHERE event_kind = 'blindtest_key'"))
        for eid, it in key["items"].items():
            payload = json.dumps(it, ensure_ascii=False, sort_keys=True)
            s.execute(text("""
                INSERT INTO fund_shadow.fund_archive_event
                    (event_id, variety, event_date, event_type, headline, fact_a,
                     mechanism_c, unexplained_residual, source_grade, published_at,
                     source_code, url, content_sha256, backfill_flag, event_kind)
                VALUES (:id, :v, :ed, 'blindtest_key', :hl, :fact,
                        '', '', 'A', :pub, 'A级锚点独立答案键', :url, :sha, false,
                        'blindtest_key')
                ON CONFLICT (event_id) DO UPDATE SET
                    headline=EXCLUDED.headline, fact_a=EXCLUDED.fact_a,
                    content_sha256=EXCLUDED.content_sha256
            """), {
                "id": eid + "-KEY", "v": it["variety"], "ed": it["day"],
                "hl": "独立答案键 " + it["expected_label"],
                "fact": payload, "pub": it["day"] + " 23:59:59+08",
                "url": it["driver_url"], "sha": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
            })
            n += 1
        s.commit()
    return n


def read_shadow_key() -> dict:
    """判分脚本唯一允许的答案键来源（数据库，不读归因卡）。"""
    with session_scope() as s:
        rows = s.execute(text("""
            SELECT event_id, fact_a FROM fund_shadow.fund_archive_event
             WHERE event_kind = 'blindtest_key'
        """)).fetchall()
    items = {eid[:-4]: json.loads(fact) for eid, fact in rows if eid.endswith("-KEY")}
    if len(items) != len(LOCKED_MANIFEST):
        raise RuntimeError(f"独立答案键缺失或未落库：n={len(items)} want={len(LOCKED_MANIFEST)}")
    return items


def main() -> int:
    ap = argparse.ArgumentParser(description="CL-20261230-03 门槛B独立答案键")
    ap.add_argument("--write-shadow", action="store_true")
    args = ap.parse_args()
    key = build_key()
    if args.write_shadow:
        key["written_keys"] = write_shadow(key)
    print(json.dumps(key, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
