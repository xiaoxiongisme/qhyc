"""CL-20270102-01：L0-F 突发事件识别与 2 小时入档 SLA 行为级测试。"""
from __future__ import annotations

from app.data.fund_event_shock import (
    SHOCK_SLA_SECONDS,
    build_event_card,
    classify_shock,
    content_sha256,
    normalize_source_grade,
    parse_published_at,
    sla_lag_seconds,
    sla_ok,
)


def test_high_shock_classification_real_event():
    r = classify_shock(
        "美以对伊朗发动新一轮军事打击",
        "美军暂停为过境霍尔木兹海峡船只提供安全保障；伊朗禁止油轮停靠波斯湾码头。",
        "CHINANEWS",
    )
    assert r["hit"] and r["severity"] == "HIGH" and r["sla_required"]
    assert "WAR_STRIKE" in r["rule_ids"] and "STRAIT_BLOCKADE" in r["rule_ids"]
    assert "MA" in r["varieties"] and "EG" in r["varieties"]
    assert r["source_grade"] == "B"  # 媒体转述不升格 A


def test_negative_control_no_false_positive():
    for title, body in [
        ("国家统计局发布2026年12月CPI同比0.6%", "居民消费价格温和回升"),
        ("甲醇港口库存47.92万吨周环比下降2.26万吨", "华东华南同步去库"),
        ("某上市公司发布三季度业绩预告", "净利润同比增长20%"),
    ]:
        r = classify_shock(title, body, "STATS_GOV")
        assert not r["hit"] and r["severity"] == "NONE", title


def test_medium_shock_does_not_require_sla():
    r = classify_shock("某甲醇装置计划外停车", "装置因故障临时停车检修", "MYSTEEL_INFO")
    assert r["hit"] and r["severity"] == "MEDIUM" and not r["sla_required"]


def test_source_grade_boundaries():
    assert normalize_source_grade("UKMTO") == "A"
    assert normalize_source_grade("CCTV", "A") == "B"  # 媒体显式声明 A 也必须降级
    assert normalize_source_grade("IFIND_NEWS") == "B"
    assert normalize_source_grade("UNKNOWN_SRC", "C") == "C"


def test_parse_published_at_meta_and_text():
    html = '<html><head><meta property="article:published_time" content="2027-01-01T21:30:00+08:00"></head></html>'
    assert parse_published_at(html) == "2027-01-01T21:30:00+08:00"
    assert parse_published_at("<p>2027年1月2日 16:28 发布</p>") == "2027-01-02T16:28:00+08:00"
    assert parse_published_at("<p>暂无时间</p>") is None  # 失败必须 fail-loud


def test_sla_exact_boundary():
    pub = "2027-01-01T21:30:00+08:00"
    assert sla_lag_seconds(pub, "2027-01-01T23:30:00+08:00") == SHOCK_SLA_SECONDS
    assert sla_ok(pub, "2027-01-01T23:30:00+08:00")
    assert sla_ok(pub, "2027-01-01T21:30:00+08:00")
    assert not sla_ok(pub, "2027-01-01T23:30:01+08:00")  # 超 2 秒即 FAIL
    assert not sla_ok(pub, "2027-01-01T21:29:59+08:00")  # 前视异常


def test_event_card_deterministic_and_four_timestamps():
    kwargs = dict(
        title="美以对伊朗发动新一轮军事打击",
        body="首轮目标为伊朗境内军事资产",
        url="https://www.chinanews.com/gj/2027/01-02/10758823.shtml",
        source_code="CHINANEWS",
        published_at="2027-01-01T21:30:00+08:00",
        varieties=["MA", "EG"],
        fact_a="美东1月1日晚特朗普宣布对伊朗发动导弹与无人机打击；以军1月2日凌晨证实联合行动",
        mechanism_c="海湾航运保险与装船摩擦上升，1月进口修复窗口后移",
        unexplained_residual="伊朗湾内浮仓实际流向待船期验证",
        backfill=True,
        collected_at="2027-01-02T19:55:00+08:00",
        ingested_at="2027-01-02T20:00:00+08:00",
    )
    a = build_event_card(**kwargs)
    b = build_event_card(**kwargs)
    assert a["event_id"] == b["event_id"]
    assert a["content_sha256"] == content_sha256(kwargs["title"], kwargs["body"], kwargs["url"])
    assert a["event_kind"] == "shock_event" and a["backfill_flag"] is True
    assert a["source_grade"] == "B"
    assert a["published_at"] != a["collected_at"] != a["ingested_at"]
    assert a["mechanism_c"] not in a["fact_a"]


def test_missing_published_at_fails_loud():
    import pytest
    with pytest.raises(ValueError):
        build_event_card(title="x", body="y", url="", source_code="CCTV",
                         published_at="", varieties=["MA"])
