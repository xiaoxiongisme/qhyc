"""CL-20270101-08：国家统计局日程表页面变更 vs 锁定清单哈希巡检。

一手依据（A 级）：
  - 2026 年日程表：https://www.stats.gov.cn/xxgk/sjfb/fbrcb/202512/t20251224_1962137.html
  - 2027 年日程表：https://www.stats.gov.cn/xw/tjxw/tzgg/202612/t20261227_1966161.html
两页注 1 均明示「发布日期为初步计划，届时可能有所调整」；注 2 明示表内 N 月行
发布上月数据。本模块把官网 HTML 表格的第 5/6 行解析为逐期 (series, report_period,
published_at)，并与 OFFICIAL_CALENDAR_LOCK 逐条全字段对拍。

设计原则：
  1. 页面 SHA256 与结构化日历 SHA256 双哈希：区分「页面非日历内容变动」和「日历改期」。
  2. 空集/解析失败 fail-loud：解析到 0 期、日期/时刻数量不足、星期与日历不符、
     页面重复表格互相矛盾，一律判 DRIFT_CHECK_FAILED，绝不当「无漂移」。
  3. 只报告、不改写锁定清单：A 级公告改期须人工核认后更新，巡检脚本禁写库改日历。
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import html
import json
import re
from html.parser import HTMLParser

from app.data.fund_publish_calendar import (
    NBS_CAL_2026,
    NBS_CAL_2027,
    OFFICIAL_CALENDAR_LOCK,
)

# 每周巡检覆盖的官方静态公告 URL → (年度, 公告标题)
NBS_DRIFT_TARGETS: dict[str, dict[str, str]] = {
    NBS_CAL_2026: {"year": "2026", "title": "2026年国家统计局主要统计信息发布日程表"},
    NBS_CAL_2027: {"year": "2027", "title": "2027年国家统计局主要统计信息发布日程表"},
}

_TITLE_TO_SERIES = {
    "居民消费价格指数月度报告": "NBS_CPI",
    "工业生产者价格指数月度报告": "NBS_PPI",
}
_WEEKDAY_CN = ("一", "二", "三", "四", "五", "六", "日")
_RE_DAY = re.compile(r"^(\d{1,2})\s*/\s*([一二三四五六日])$")
_RE_TIME = re.compile(r"^(\d{1,2})[:：](\d{2})$")


class _TableParser(HTMLParser):
    """仅提取 <tr>/<td> 单元格文本矩阵，不依赖第三方 HTML 库。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._cur: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._cur = []
        elif tag == "td" and self._cur is not None:
            self._cell = []

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "td" and self._cur is not None and self._cell is not None:
            self._cur.append(re.sub(r"\s+", "", html.unescape("".join(self._cell))))
            self._cell = None
        elif tag == "tr" and self._cur is not None:
            self.rows.append(self._cur)
            self._cur = None


def canonical_calendar_sha256(entries: list[dict[str, str]]) -> str:
    """结构化日历的规范化哈希：只含 (series_code, report_period, published_at)。"""
    canon = sorted(
        (e["series_code"], e["report_period"], e["published_at"])
        for e in entries
    )
    payload = json.dumps(canon, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def lock_expectation(url: str) -> list[dict[str, str]]:
    """从单一锁定清单取出某静态 URL 下 NBS_CPI / NBS_PPI 的逐期锚。"""
    return [
        dict(series_code=r["series_code"], report_period=r["report_period"],
             published_at=r["published_at"].replace("T", " ")[:16])
        for r in OFFICIAL_CALENDAR_LOCK
        if r["source_code"] == "STATS_GOV"
        and r["evidence_url"] == url
        and r["series_code"] in ("NBS_CPI", "NBS_PPI")
    ]


def _parse_block(rows: list[list[str]], idx: int, year: int,
                 series_code: str, url: str) -> tuple[list[dict[str, str]], list[str]]:
    """解析单个 (日期行, 时刻行) 块；返回 (entries, errors)。"""
    day_cells = rows[idx][2:]
    errs: list[str] = []
    if len(day_cells) != 12:
        return [], [f"{series_code}: 日期单元格数={len(day_cells)}，期望 12"]
    if idx + 1 >= len(rows):
        return [], [f"{series_code}: 缺少时刻行"]
    time_cells = rows[idx + 1]
    if len(time_cells) != 12:
        return [], [f"{series_code}: 时刻单元格数={len(time_cells)}，期望 12"]

    entries: list[dict[str, str]] = []
    for month in range(1, 13):
        dm = _RE_DAY.match(day_cells[month - 1])
        tm = _RE_TIME.match(time_cells[month - 1])
        if not dm or not tm:
            errs.append(f"{series_code}: {month}月单元格非法 day={day_cells[month-1]!r} "
                        f"time={time_cells[month-1]!r}")
            continue
        day, wd_cn = int(dm.group(1)), dm.group(2)
        hh, mm = int(tm.group(1)), int(tm.group(2))
        try:
            pub_date = _dt.date(year, month, day)
        except ValueError as exc:
            errs.append(f"{series_code}: {year}-{month:02d}-{day:02d} 非法日期 {exc}")
            continue
        wd_expect = _WEEKDAY_CN[pub_date.weekday()]
        if wd_cn != wd_expect:
            errs.append(f"{series_code}: {pub_date.isoformat()} 公告星期={wd_cn} "
                        f"计算星期={wd_expect}")
        hhmm = f"{hh:02d}:{mm:02d}"
        # 注 2：表内 N 月行发布上月数据（1 月行发布上年 12 月）
        rp_year, rp_month = (year - 1, 12) if month == 1 else (year, month - 1)
        entries.append({
            "series_code": series_code,
            "report_period": f"{rp_year:04d}-{rp_month:02d}",
            "published_at": f"{pub_date.isoformat()} {hhmm}",
            "table_month": f"{year}-{month:02d}",
            "weekday_cn": wd_cn,
            "evidence_url": url,
        })
    return entries, errs


def parse_nbs_schedule_html(html_text: str, year: int, url: str = "") -> dict:
    """从统计局静态公告 HTML 解析 CPI/PPI 逐期发布日，返回结构化结果。"""
    parser = _TableParser()
    parser.feed(html_text)
    rows = parser.rows
    blocks: list[list[dict[str, str]]] = []
    errs: list[str] = []
    for idx, row in enumerate(rows):
        if len(row) < 14:
            continue
        title = row[1]
        series = _TITLE_TO_SERIES.get(title)
        if series is None:
            continue
        entries, e = _parse_block(rows, idx, year, series, url)
        errs.extend(e)
        if entries:
            blocks.append(entries)

    # 2027 页面存在重复渲染的同一张表；按 series 分组比较，
    # 若同一 series 出现多份互相矛盾的日历必须 fail-loud（CPI 与 PPI 本就不同，不混判）。
    by_series: dict[str, set[str]] = {}
    for b in blocks:
        ser = b[0]["series_code"]
        by_series.setdefault(ser, set()).add(canonical_calendar_sha256(b))
    for ser, shas in sorted(by_series.items()):
        if len(shas) > 1:
            errs.append(f"页面重复表格互相矛盾: {ser} 有 {len(shas)} 种不同日历")
    for ser in ("NBS_CPI", "NBS_PPI"):
        if len(by_series.get(ser, ())) != 1:
            errs.append(f"{ser} 缺少唯一解析块: {len(by_series.get(ser, ()))}")
    # 同一 series 的多份一致渲染块只取一份（2027 页面重复渲染同一张表）
    chosen: list[dict[str, str]] = []
    for ser in ("NBS_CPI", "NBS_PPI"):
        matches = [b for b in blocks if b[0]["series_code"] == ser]
        if matches:
            chosen.extend(matches[0])
    entries = chosen
    if len(entries) != 24:
        errs.append(f"解析期数={len(entries)}，期望 24（CPI/PPI 各 12 期）")
    return {
        "year": year,
        "url": url,
        "entries": entries,
        "parse_errors": errs,
        "n_blocks": len(blocks),
        "calendar_sha256": canonical_calendar_sha256(entries) if entries else "",
    }


def compare_schedule_to_lock(parsed: dict, lock_entries: list[dict[str, str]]) -> dict:
    """页面解析结果与锁定清单逐条对拍，输出结构化差异分类。"""
    page_map = {(e["series_code"], e["report_period"]): e["published_at"]
                for e in parsed["entries"]}
    lock_map = {(e["series_code"], e["report_period"]): e["published_at"]
                for e in lock_entries}
    rescheduled, added, removed = [], [], []
    for key in sorted(page_map.keys() | lock_map.keys()):
        p, l = page_map.get(key), lock_map.get(key)
        if p is not None and l is None:
            added.append({"series_code": key[0], "report_period": key[1], "page": p})
        elif p is None and l is not None:
            removed.append({"series_code": key[0], "report_period": key[1], "lock": l})
        elif p != l:
            rescheduled.append({
                "series_code": key[0], "report_period": key[1],
                "lock": l, "page": p,
            })
    page_sha = parsed["calendar_sha256"]
    lock_sha = canonical_calendar_sha256(lock_entries)
    errs = list(parsed["parse_errors"])
    if not errs and (page_sha != lock_sha or added or removed or rescheduled):
        pass  # 真实改期，由 status 区分，不混入 parse_errors
    if not parsed["entries"]:
        errs.append("空集拒绝：未解析到任何 CPI/PPI 期次")
    if errs:
        status = "DRIFT_CHECK_FAILED"
    elif rescheduled or added or removed:
        status = "DRIFT_DETECTED"
    else:
        status = "DRIFT_NONE"
    return {
        "status": status,
        "url": parsed["url"],
        "year": parsed["year"],
        "page_calendar_sha256": page_sha,
        "lock_calendar_sha256": lock_sha,
        "calendar_hash_equal": page_sha == lock_sha and bool(page_sha),
        "n_page": len(page_map),
        "n_lock": len(lock_map),
        "rescheduled": rescheduled,
        "added": added,
        "removed": removed,
        "parse_errors": errs,
    }


def evaluate_page(html_text: str, url: str) -> dict:
    """页面 HTML → 完整巡检结果（含页面 SHA256、结构化哈希与逐条差异）。"""
    meta = NBS_DRIFT_TARGETS.get(url, {})
    year = int(meta.get("year", "0")) if meta else 0
    parsed = parse_nbs_schedule_html(html_text, year, url)
    result = compare_schedule_to_lock(parsed, lock_expectation(url))
    result["page_sha256"] = hashlib.sha256(html_text.encode("utf-8")).hexdigest()
    result["title"] = meta.get("title", "")
    return result
