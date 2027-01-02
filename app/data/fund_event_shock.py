"""CL-20270102-01：L0-F 突发事件识别、发布时点解析与事件卡构造（纯标准库）。

设计约束：
1. 四时点分离：published_at（首次公开，PIT 锚）≠ collected_at ≠ ingested_at ≠ event_date。
2. A/B/C 严格分层：官方一手机构才允许 A 级；权威媒体转述一律 B 级并注明原始主体。
3. fact_a 只写可核实事实，机制推断单列 mechanism_c，未解释残差单列 unexplained_residual；
   文本永不直入策略。
4. 事件 ID 由「来源+标题+发布时间+原文哈希」确定性派生，采集幂等；
   published_at 解析失败必须 fail-loud，禁止用采集时刻冒充首次公开时间。
"""
from __future__ import annotations

import hashlib
import html as _html
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

TZ_CN = timezone(timedelta(hours=8))
SHOCK_SLA_SECONDS = 7200  # 2 小时入档硬门槛
WATCH_FRESH_HOURS = 2

# 仅一手发布主体（政府/军队/交易所/官方航行警告机构）允许 A 级
A_OFFICIAL_SOURCE_CODES = frozenset({
    "STATS_GOV", "CUSTOMS_GOV", "WHITEHOUSE", "IDF", "CENTCOM", "UKMTO",
    "SHFE", "INE", "DCE", "CZCE", "GFEX", "CFFEX", "CSRC", "NDRC", "NEA",
})

# 权威媒体转述 → B 级，不升格为一手
B_MEDIA_SOURCE_CODES = frozenset({
    "CHINANEWS", "CCTV", "STCN", "CLS", "JIN10", "IFIND_NEWS", "MYSTEEL_INFO",
    "XINHUA", "REUTERS", "BLOOMBERG", "AP", "AFP",
})

# 规则表：severity=HIGH 触发 2 小时 SLA 与强制入档
SHOCK_RULES: list[dict[str, Any]] = [
    {
        "rule_id": "WAR_STRIKE",
        "severity": "HIGH",
        "shock_type": "military_strike",
        "varieties": ["MA", "EG", "SC", "CU"],
        "patterns": [r"军事打击", r"空袭", r"导弹(?:袭击|打击|发射)", r"轰炸",
                     r"宣布(?:战争|开战)", r"战争(?:升级|爆发)", r"联合军事行动"],
        "context": [r"伊朗", r"中东", r"霍尔木兹", r"以色列", r"美国", r"美军", r"能源设施", r"港口"],
    },
    {
        "rule_id": "STRAIT_BLOCKADE",
        "severity": "HIGH",
        "shock_type": "shipping_disruption",
        "varieties": ["MA", "EG", "SC", "LPG", "CU"],
        "patterns": [r"封锁(?:海峡|航道|港口)", r"暂停(?:护航|通行)", r"禁止(?:油轮|船只)",
                     r"布雷", r"航道中断", r"航运中断", r"禁止停靠", r"海峡通行受阻"],
        "context": [r"霍尔木兹", r"波斯湾", r"阿曼湾", r"红海", r"海峡", r"油轮", r"商船"],
    },
    {
        "rule_id": "SANCTION_EMBARGO",
        "severity": "HIGH",
        "shock_type": "trade_restriction",
        "varieties": ["MA", "EG", "SC", "CU", "AL"],
        "patterns": [r"禁运", r"出口禁令", r"进口禁令", r"停止装船", r"码头停装",
                     r"暂停装运", r"制裁"],
        "context": [r"伊朗", r"俄罗斯", r"中东", r"原油", r"甲醇", r"乙二醇", r"港口", r"能源"],
    },
    {
        "rule_id": "FORCE_MAJEURE",
        "severity": "HIGH",
        "shock_type": "supply_outage",
        "varieties": ["MA", "EG", "CU", "SC"],
        "patterns": [r"不可抗力", r"全面停产", r"装置全停", r"断供", r"停供",
                     r"宣布(?:停产|停车)"],
        "context": [r"甲醇", r"乙二醇", r"装置", r"工厂", r"炼厂", r"气田", r"油田"],
    },
    {
        "rule_id": "LOCAL_OUTAGE",
        "severity": "MEDIUM",
        "shock_type": "local_supply_disruption",
        "varieties": ["MA", "EG", "CU", "SC"],
        "patterns": [r"装置(?:计划外|临时|故障|非计划)?停车", r"(?:计划外|临时|故障|非计划)停车",
                     r"检修延期", r"爆炸", r"火灾", r"罢工", r"港口关闭"],
        "context": [r"甲醇", r"乙二醇", r"装置", r"港口", r"油轮", r"炼厂"],
    },
]

_PUB_META_RE = re.compile(
    r"<meta[^>]+(?:name|property)\s*=\s*[\"'](?:article:published_time|pubdate|publishdate|"
    r"publish_time|og:updated_time|date)[\"'][^>]+content\s*=\s*[\"']([^\"']+)[\"']",
    re.I,
)
_PUB_META_REV_RE = re.compile(
    r"<meta[^>]+content\s*=\s*[\"']([^\"']+)[\"'][^>]+(?:name|property)\s*=\s*[\"']"
    r"(?:article:published_time|pubdate|publishdate|publish_time|date)[\"']",
    re.I,
)
_PUB_TEXT_RE = re.compile(
    r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})[日]?[ T]*(\d{1,2}):(\d{2})(?::(\d{2}))?"
)


def normalize_source_grade(source_code: str, explicit: str | None = None) -> str:
    """A/B/C 分级：只有一手权威主体允许 A 级；显式声明不得越过 A 级上限。"""
    code = (source_code or "").upper()
    if explicit is not None and explicit not in ("A", "B", "C"):
        raise ValueError(f"非法来源分级: {explicit}")
    if code in A_OFFICIAL_SOURCE_CODES:
        return "A" if explicit in (None, "A") else explicit
    if code in B_MEDIA_SOURCE_CODES:
        return "B" if explicit in (None, "A", "B") else "C"
    return explicit or "B"


def parse_published_at(html_text: str) -> str | None:
    """从 HTML 元数据或正文时间串提取首次公开时间，统一 +08:00；失败返回 None（fail-loud）。"""
    for pat in (_PUB_META_RE, _PUB_META_REV_RE):
        m = pat.search(html_text or "")
        if m:
            got = _parse_dt(m.group(1))
            if got is not None:
                return got
    m = _PUB_TEXT_RE.search(_html.unescape(html_text or ""))
    if m:
        y, mo, d, hh, mm, ss = m.groups()
        try:
            dt = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0), tzinfo=TZ_CN)
            return dt.isoformat(timespec="seconds")
        except ValueError:
            return None
    return None


def _parse_dt(raw: str) -> str | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ_CN)
        return dt.astimezone(TZ_CN).isoformat(timespec="seconds")
    except ValueError:
        m = _PUB_TEXT_RE.search(s)
        if not m:
            return None
        y, mo, d, hh, mm, ss = m.groups()
        try:
            return datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0),
                            tzinfo=TZ_CN).isoformat(timespec="seconds")
        except ValueError:
            return None


def classify_shock(title: str, body: str = "", source_code: str = "") -> dict[str, Any]:
    """重大供给冲击识别：须同时命中规则关键词与上下文词；返回最高严重度与规则明细。"""
    text = f"{title or ''}\n{body or ''}"
    hits = []
    severity = "NONE"
    varieties: set[str] = set()
    shock_types: set[str] = set()
    for rule in SHOCK_RULES:
        if any(re.search(p, text) for p in rule["patterns"]) and any(
                re.search(c, text) for c in rule["context"]):
            hits.append(rule["rule_id"])
            varieties.update(rule["varieties"])
            shock_types.add(rule["shock_type"])
            if rule["severity"] == "HIGH":
                severity = "HIGH"
            elif severity == "NONE":
                severity = "MEDIUM"
    return {
        "hit": bool(hits),
        "severity": severity,
        "sla_required": severity == "HIGH",
        "rule_ids": hits,
        "varieties": sorted(varieties),
        "shock_types": sorted(shock_types),
        "source_grade": normalize_source_grade(source_code),
    }


def content_sha256(title: str, body: str, url: str = "") -> str:
    payload = json.dumps(
        {"title": (title or "").strip(), "body": (body or "").strip(), "url": (url or "").strip()},
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_event_card(
    *,
    title: str,
    body: str,
    url: str,
    source_code: str,
    published_at: str,
    varieties: list[str],
    event_date: str | None = None,
    fact_a: str = "",
    mechanism_c: str = "",
    unexplained_residual: str = "",
    backfill: bool = False,
    collected_at: str | None = None,
    ingested_at: str | None = None,
    source_grade: str | None = None,
) -> dict[str, Any]:
    """构造 L0-F shock_event 事件卡；确定性 ID 保证重复采集幂等。"""
    if not published_at:
        raise ValueError("published_at 缺失，禁止用采集时间冒充首次公开时间")
    pub = datetime.fromisoformat(published_at)
    if pub.tzinfo is None:
        pub = pub.replace(tzinfo=TZ_CN)
    pub_iso = pub.astimezone(TZ_CN).isoformat(timespec="seconds")
    sha = content_sha256(title, body, url)
    event_id = "SHOCK-" + hashlib.sha256(
        f"{source_code}|{pub_iso}|{sha}".encode("utf-8")).hexdigest()[:16]
    grade = normalize_source_grade(source_code, source_grade)
    now_iso = datetime.now(TZ_CN).isoformat(timespec="seconds")
    return {
        "event_id": event_id,
        "variety": (varieties or ["MA"])[0],
        "event_date": event_date or pub.date().isoformat(),
        "event_type": "supply_shock",
        "headline": (title or "").strip(),
        "fact_a": (fact_a or (title or "").strip()),
        "mechanism_c": mechanism_c or "",
        "unexplained_residual": unexplained_residual or "",
        "source_grade": grade,
        "published_at": pub_iso,
        "collected_at": collected_at or now_iso,
        "ingested_at": ingested_at or now_iso,
        "source_code": source_code,
        "url": url or "",
        "content_sha256": sha,
        "backfill_flag": bool(backfill),
        "event_kind": "shock_event",
        "varieties_all": varieties or ["MA"],
    }


def sla_lag_seconds(published_at: str, ingested_at: str) -> float:
    """入档滞后秒数；负值表示入库早于公开（前视异常）。"""
    pub = datetime.fromisoformat(published_at)
    ing = datetime.fromisoformat(ingested_at)
    if pub.tzinfo is None:
        pub = pub.replace(tzinfo=TZ_CN)
    if ing.tzinfo is None:
        ing = ing.replace(tzinfo=TZ_CN)
    return (ing - pub).total_seconds()


def sla_ok(published_at: str, ingested_at: str) -> bool:
    lag = sla_lag_seconds(published_at, ingested_at)
    return 0.0 <= lag <= SHOCK_SLA_SECONDS
