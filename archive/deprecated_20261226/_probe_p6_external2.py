#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""六期审计·外部补全「第二轮：站点内自愈 + 可回溯性」实证（只读，不写库）。

第一轮已证：统计局发布页 / DCE 首页可达；SHFE 超时；猜测路径 404。
本轮改用 scrapling-qi 的「语义定位 + 站点内自愈」：从可达首页提取真实的
「仓单/日报/统计/发布/日程」入口链接，判断补数据的真实入口是否存在，
并核对页面是否标注「发布时间/发布日程」（§14/§15/§16/§18 最缺的时点依据）。

诚实边界（不假装跑通历史回溯）：
  - 本轮只做「入口定位 + 时点规则可见性」，不逐日过瑞数抓历史数据；
  - DCE 逐日历史可回溯性引用 scrapling-qi/dce-case.md 既有实测（173 天/26 品种），
    不在此重复开发采集器，也不碰生产库（纪律：研究分支、不写 l0_raw）。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime

RESULT = {}

try:
    from scrapling.fetchers import StealthyFetcher
except Exception as e:
    print(f"[import] {e}", flush=True)
    StealthyFetcher = None

EXE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"

# 从首页/发布页里找的语义关键词
LINK_KWS = ("仓单", "日报", "统计", "发布", "日程", "数据", "持仓", "行情")
# 页面上判断「是否标注发布时间规则」的特征词
TIME_KWS = ("发布时间", "发布日程", "发布日程表", "每日", "盘后", "15:00", "16:00",
            "更新", "公布", "release", "calendar")


def scrape(key, url, timeout=30):
    t0 = time.time()
    rec = {"url": url}

    def worker():
        try:
            page = StealthyFetcher.fetch(url, headless=True, executable_path=EXE,
                                         network_idle=True, timeout=25000, retries=1)
            status = getattr(page, "status", None)
            html = (getattr(page, "html_content", "") or "")
            text = html[:400000]
            links = []
            try:
                for a in page.css("a"):
                    try:
                        href = a.attrib.get("href", "")
                        label = (a.text or "").strip()
                    except Exception:
                        continue
                    if href and any(k in label for k in LINK_KWS):
                        links.append({"label": label[:40], "href": href[:160]})
            except Exception as e:
                rec["link_error"] = str(e)[:120]
            # 去重
            seen, uniq = set(), []
            for l in links:
                if l["href"] not in seen:
                    seen.add(l["href"]); uniq.append(l)
            time_hits = [k for k in TIME_KWS if k in text]
            rec.update({
                "status": status, "n_bytes": len(text),
                "reachable": status in (200, None) and len(text) > 200,
                "matched_links": uniq[:25],
                "n_matched_links": len(uniq),
                "time_rule_keyword_hits": time_hits,
                "sample": text[:200].replace("\n", " "),
            })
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
          f"links={rec.get('n_matched_links')} time_hits={rec.get('time_rule_keyword_hits')} "
          f"{rec['elapsed_s']}s", flush=True)
    if rec.get("matched_links"):
        for l in rec["matched_links"][:8]:
            print(f"    · {l['label']} -> {l['href']}", flush=True)


def main():
    print(f"[env] scrapling={'OK' if StealthyFetcher else 'MISSING'} "
          f"{datetime.now():%Y-%m-%d %H:%M:%S}", flush=True)
    if StealthyFetcher is None:
        return
    # DCE 首页：找仓单/日报/统计真实入口
    scrape("dce_home_links", "http://www.dce.com.cn/")
    # 统计局最新发布页：找发布日程/发布时间
    scrape("stats_release_links", "http://www.stats.gov.cn/sj/zxfb/")
    # 统计局可能的历史数据/日程入口（第一轮 404 的自愈候选）
    scrape("stats_sjzx", "http://www.stats.gov.cn/sj/", 26)

    summary = {
        "probed_at": datetime.now().isoformat(timespec="seconds"),
        "n_reachable": sum(1 for v in RESULT.values() if v.get("reachable")),
        "results": RESULT,
        "honest_boundary": [
            "入口可达 ≠ 历史逐日「发布时刻」可回溯；交易所/统计局多只保留当期或按日查询，逐笔时刻存档罕见",
            "能补的多为：①发布规则/日程（规则性先验，为 shift(lag) 的 lag 选择提供外部锚点）②历史数值（需逐日过瑞数，dce-case 已证 DCE 持仓排名可回溯 173 天）",
            "§16 macro 的「不启动」另有「无被过滤对象」独立逻辑理由，补数据不翻案",
            "§14/§15/§18 发布时点补强的是依据强度，非既有『无准入/退役』主结论",
            "本轮只读探测，未写 l0_raw/生产库、未 push、仍在研究分支",
        ],
    }
    out = sys.argv[1] if len(sys.argv) > 1 else "/tmp/probe_p6_external2.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1, default=str)
    print(f"saved {out}", flush=True)


if __name__ == "__main__":
    main()
