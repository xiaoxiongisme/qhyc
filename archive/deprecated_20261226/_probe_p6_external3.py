#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""六期审计·外部补全第三轮：核验第二轮自愈到的「真实入口」页面内容。

第二轮站点内自愈找到：
  - 国家统计局「发布日程」真实路径 /sj/fbrc/bnxxfb/（第一轮猜 /zxfb/fbrc/ 是 404）
  - DCE「历史数据」/dce/channel/list/164.html、「会员成交持仓统计」166.html
本轮抓取这些真实页，核验是否真含「发布日程/时刻」「历史查询/下载」内容，
把「补全可行性」从『入口存在』坐实到『页面确有可用信息』。只读，不写库。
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
try:
    from scrapling.fetchers import StealthyFetcher
except Exception as e:
    print(f"[import] {e}", flush=True)
    StealthyFetcher = None
EXE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

CHECKS = [
    ("stats_schedule", "https://www.stats.gov.cn/sj/fbrc/bnxxfb/",
     ["发布", "日程", "月", "日", "时间", "指标"],
     "§16 macro 发布日程：能否拿到每月发布日期/时刻规则"),
    ("dce_history", "http://www.dce.com.cn/dce/channel/list/164.html",
     ["历史", "数据", "下载", "年度", "日期"],
     "§18 仓单/§12 历史数据：DCE 历史数据入口是否可下载"),
    ("dce_member_rank", "http://www.dce.com.cn/dce/channel/list/166.html",
     ["持仓", "成交", "会员", "统计", "日报"],
     "§15 会员持仓因子：DCE 会员成交持仓统计入口"),
]


def probe(key, url, kws, gap, timeout=30):
    t0 = time.time()
    rec = {"url": url, "gap": gap, "kws": kws}

    def worker():
        try:
            page = StealthyFetcher.fetch(url, headless=True, executable_path=EXE,
                                         network_idle=True, timeout=25000, retries=1)
            html = (getattr(page, "html_content", "") or "")[:400000]
            text = html
            status = getattr(page, "status", None)
            hits = [k for k in kws if k in text]
            # 抽取含「发布/日程/时刻」的少量上下文片段
            import re
            snippets = []
            for kw in ("发布日程", "发布时间", "日程", "历史数据", "下载"):
                for m in re.finditer(kw, text):
                    seg = re.sub(r"<[^>]+>", "", text[max(0, m.start() - 40):m.start() + 60])
                    snippets.append(seg.replace("\n", " ").strip()[:100])
                    break
            links = []
            try:
                for a in page.css("a"):
                    href = a.attrib.get("href", ""); label = (a.text or "").strip()
                    if href and any(k in label for k in ("下载", "历史", "年度", "月度", "日报", "仓单", "日程")):
                        links.append({"label": label[:30], "href": href[:140]})
            except Exception as exc:
                logger.warning("[silent-swallow] 异常被静默忽略（此处原本为 pass）: %s", exc, exc_info=True)
            rec.update({"status": status, "n_bytes": len(text),
                        "reachable": status in (200, None) and len(text) > 200,
                        "keyword_hits": hits, "snippets": snippets[:6],
                        "matched_links": links[:10], "sample": text[:160].replace("\n", " ")})
        except Exception as e:
            rec.update({"status": "EXC", "reachable": False,
                        "error": f"{type(e).__name__}: {e}"[:200]})

    th = threading.Thread(target=worker, daemon=True)
    th.start(); th.join(timeout=timeout)
    if th.is_alive():
        rec.update({"status": "TIMEOUT", "reachable": False, "error": f">{timeout}s"})
    rec["elapsed_s"] = round(time.time() - t0, 1)
    RESULT[key] = rec
    print(f"[{key}] status={rec.get('status')} reachable={rec.get('reachable')} "
          f"hits={rec.get('keyword_hits')} {rec['elapsed_s']}s", flush=True)
    for s in rec.get("snippets", []):
        print(f"    片段: {s}", flush=True)
    for l in rec.get("matched_links", [])[:6]:
        print(f"    链接: {l['label']} -> {l['href']}", flush=True)


def main():
    print(f"[env] {'OK' if StealthyFetcher else 'MISSING'} {datetime.now():%H:%M:%S}", flush=True)
    if StealthyFetcher is None:
        return
    for key, url, kws, gap in CHECKS:
        probe(key, url, kws, gap)
    summary = {
        "probed_at": datetime.now().isoformat(timespec="seconds"),
        "n_reachable": sum(1 for v in RESULT.values() if v.get("reachable")),
        "results": RESULT,
        "honest_boundary": [
            "入口存在 + 页面有发布日程/历史查询 = 补数据『可行性成立』，但仍是规则/入口层，非『已重建历史逐日发布时刻』",
            "§16 结论另有『无被过滤对象』独立理由，补日程不翻案；§14/§15/§18 补时点是强化依据非改主结论",
            "逐日发布时刻的历史重建需逐交易日过瑞数 + 站点留档，成本高、成功率未验证；本轮未做",
            "只读探测，未写生产库、未 push、仍在研究分支",
        ],
    }
    out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/probe_p6_external3.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1, default=str)
    print(f"saved {out}", flush=True)


if __name__ == "__main__":
    main()
