#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""六期审计·外部数据补全「可行性实证探测」（只读，不写库、不改生产）。

对应缺口（V2样本外崩塌排查.md）：
  - §14/§15/§18 发布时点：available_at≡trade_date、created_at 批量回填
      → 想补「交易所每日仓单/现货/持仓的真实发布时刻或发布规则」
  - §16 macro 稀疏 + 时点不可对齐 → 想补「统计局/央行发布日程」
  - §21 保证金率 2021-22 缺 → 想补「交易所历史保证金调整公告」
  - §12 member_position_rank / 仓单 → DCE 端点是否仍可采（复用 scrapling-qi/dce-case）

方法：scrapling StealthyFetcher（本机 Edge），每个目标 threading 超时包裹，
记录 status / 标题 / 关键词命中 / 异常类型 → 判断「可达 / 反爬 / 不可达 / 无历史存档」。
诚实边界：**本脚本只探可达性与规则性信息，不证明历史逐日发布时刻可回溯**。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime
import logging

logger = logging.getLogger(__name__)

RESULT = {}


def try_import():
    try:
        from scrapling.fetchers import StealthyFetcher, Fetcher
        return StealthyFetcher, Fetcher
    except Exception as e:
        print(f"[import] scrapling 不可用: {e}", flush=True)
        return None, None


StealthyFetcher, Fetcher = try_import()
EXE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

# (key, url, 关键词, 对应缺口, 说明)
TARGETS = [
    ("stats_release", "http://www.stats.gov.cn/sj/zxfb/",
     ["发布", "统计"], "§16 macro 发布日程",
     "国家统计局最新发布页；看是否可达、是否列发布日程/时间"),
    ("stats_calendar", "http://www.stats.gov.cn/sj/zxfb/fbrc/",
     ["日程", "发布", "时间"], "§16 macro 发布日程",
     "统计数据发布日程表（若存在，可提供每月发布日规则）"),
    ("dce_report_root", "http://www.dce.com.cn/",
     ["大商所", "仓单", "日报"], "§14/§15/§18 发布时点 / §12 持仓排名",
     "DCE 首页；复用 dce-case 已知 http + 瑞数路径"),
    ("dce_warehouse_page", "http://www.dce.com.cn/dcereport/publicweb/dailystat/index.html",
     ["仓单", "日报", "持仓"], "§18 仓单历史覆盖",
     "DCE 日报入口页；看仓单日报是否可定位"),
    ("shfe_root", "https://www.shfe.com.cn/",
     ["上期所", "仓单", "日报"], "§18 仓单 / §21 保证金率",
     "上期所首页；https 可能被本机代理挡（改 http 再试）"),
]


def probe_one(key, url, kws, gap, note):
    """单目标探测，带超时包裹。结果写回 RESULT[key]。"""
    t0 = time.time()
    rec = {"url": url, "gap": gap, "note": note, "keywords": kws}

    def worker():
        try:
            if StealthyFetcher is None:
                rec.update({"status": "no_lib", "error": "scrapling 未安装"})
                return
            page = StealthyFetcher.fetch(
                url, headless=True, executable_path=EXE,
                network_idle=True, timeout=25000, retries=1,
            )
            status = getattr(page, "status", None)
            text = (getattr(page, "html_content", "") or "")[:200000]
            title = ""
            try:
                tnode = page.css("title")
                if tnode:
                    title = (tnode[0].text or "")[:120]
            except Exception as exc:
                logger.warning("[silent-swallow] 异常被静默忽略（此处原本为 pass）: %s", exc, exc_info=True)
            hits = [k for k in kws if k in text]
            rec.update({
                "status": status,
                "title": title,
                "n_bytes": len(text),
                "keyword_hits": hits,
                "reachable": status in (200, None) and len(text) > 200,
                "looks_challenge": ("Just a moment" in text or "412" in str(status)
                                    or len(text) < 500),
                "sample": text[:300].replace("\n", " "),
            })
        except Exception as e:
            rec.update({"status": "EXC", "error": f"{type(e).__name__}: {e}"[:300],
                        "reachable": False})

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    th.join(timeout=32)
    if th.is_alive():
        rec.update({"status": "TIMEOUT", "reachable": False,
                    "error": "单源超过 32s，判定为不可达/被拦（已放行，不拖垮整批）"})
    rec["elapsed_s"] = round(time.time() - t0, 1)
    RESULT[key] = rec
    print(f"[{key}] status={rec.get('status')} reachable={rec.get('reachable')} "
          f"bytes={rec.get('n_bytes')} hits={rec.get('keyword_hits')} "
          f"challenge={rec.get('looks_challenge')} {rec['elapsed_s']}s "
          f"err={rec.get('error','')[:80]}", flush=True)


def main():
    print(f"[env] scrapling={'OK' if StealthyFetcher else 'MISSING'} "
          f"edge={EXE} time={datetime.now():%Y-%m-%d %H:%M:%S}", flush=True)
    for key, url, kws, gap, note in TARGETS:
        probe_one(key, url, kws, gap, note)

    # http 兜底：被代理挡 https 的目标
    if RESULT.get("shfe_root", {}).get("status") in ("EXC", "TIMEOUT", None):
        print("[fallback] shfe 改走 http", flush=True)
        probe_one("shfe_root_http", "http://www.shfe.com.cn/",
                  ["上期所", "仓单"], "§18 仓单 / §21 保证金率",
                  "https 被挡后的 http 兜底")

    summary = {
        "probed_at": datetime.now().isoformat(timespec="seconds"),
        "scrapling_available": StealthyFetcher is not None,
        "n_targets": len(RESULT),
        "n_reachable": sum(1 for v in RESULT.values() if v.get("reachable")),
        # 诚实边界：可达 ≠ 历史逐日发布时刻可补
        "honest_boundary": [
            "可达性只证明『现在能连上交易所/统计局站点』，不证明『历史逐日发布时刻有存档可回溯』",
            "能补的多为『发布规则/日程』（如盘后发布、每月发布日），属规则性先验，可为 lag 设定提供外部锚点",
            "逐日精确 available_at 的历史重建，需要对每个交易日单独过反爬 + 站点保留历史存档，成本高、成功率未验证",
            "本次只探可达性，未写库、未改生产、未 push",
        ],
        "results": RESULT,
    }
    print("\n=== 汇总 ===", flush=True)
    print(json.dumps({k: {"reachable": v.get("reachable"), "status": v.get("status"),
                          "hits": v.get("keyword_hits")} for k, v in RESULT.items()},
                     ensure_ascii=False, indent=1), flush=True)
    out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/probe_p6_external.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1, default=str)
    print(f"saved {out}", flush=True)


if __name__ == "__main__":
    main()
