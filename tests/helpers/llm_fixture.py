"""P0-05A 离线测试夹具：种子一个 schema.sql 初始化的临时库并登记证据包。

只使用临时数据库 + 离线 fixture；不访问外网、不调用付费模型、不写生产库。
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def create_seeded_db(path: Path, *, as_of: str = "2026-08-03") -> list[str]:
    """创建 schema.sql 初始化的库，为热门池全部代码种下最小完整截面。"""
    sys.path.insert(0, str(SRC))
    from astock.financial.observations import observe_financial_values, upsert_disclosure
    from astock.llm.pool import load_hot_pool

    conn = sqlite3.connect(path)
    try:
        conn.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
    finally:
        conn.close()
    codes = load_hot_pool()
    as_of_date = date.fromisoformat(as_of)

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        for index, code in enumerate(codes):
            conn.execute(
                "INSERT INTO stock_basic(code,name,market,industry,list_date) VALUES(?,?,?,?,?)",
                (code, f"股票{index}", "上交所" if code.startswith("6") else "深交所", "测试行业", "2010-01-01"),
            )
            upsert_disclosure(
                conn, code=code, report_date="2026-03-31", disclosure_date="2026-04-25",
                date_quality="actual", date_source="fixture", observed_at="2026-04-26 10:00:00",
            )
            observe_financial_values(
                conn, code=code, report_date="2026-03-31",
                values={"revenue": 1e9, "net_profit": 1e8, "eps": 1.5, "roe": 12.0,
                        "debt_ratio": 30.0, "gross_margin": 40.0},
                data_source="fixture", observed_at="2026-04-26 10:00:00",
            )
            conn.execute(
                "INSERT INTO market_snapshot(code,trade_date,quote_time,close,pe_ttm,pb,total_market_cap,float_market_cap,turnover,source)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (code, as_of, "20260803150000", 50 + index, 20, 2.0, 1e11, 8e10, 1.5, "腾讯 qt.gtimg.cn"),
            )
            conn.execute(
                "INSERT INTO capital_flow(code,trade_date,main_net_inflow,sm_net_inflow,mid_net_inflow,lg_net_inflow,max_net_inflow)"
                " VALUES(?,?,?,?,?,?,?)",
                (code, as_of, 1e7, 2e6, 3e6, 4e6, 5e6),
            )
            conn.execute(
                "INSERT INTO capital_flow_summary(code,trade_date,close,net_inflow,large_order_inflow,turnover,source)"
                " VALUES(?,?,?,?,?,?,?)",
                (code, as_of, 50 + index, 8e6, 5e6, 1.2, "新浪资金流备用"),
            )
            conn.execute(
                "INSERT INTO stock_news(code,title,publish_time,source,url) VALUES(?,?,?,?,?)",
                (code, f"{code} 业绩预告", "2026-08-02 09:30:00", "证券时报", f"url/{code}/1"),
            )
            conn.execute(
                "INSERT INTO stock_concept(code,concept_code,concept_name,source) VALUES(?,?,?,?)",
                (code, "BK0477", "白酒", "东方财富slist"),
            )
            conn.execute(
                "INSERT INTO stock_rating(code,rate_date,rating,total_score,value_score,momentum_score,quality_score)"
                " VALUES(?,?,?,?,?,?,?)",
                (code, "2026-08-01", "B", 65, 60, 70, 65),
            )

        trading_days: list[date] = []
        day = as_of_date
        while len(trading_days) < 60:
            if day.weekday() < 5:
                trading_days.append(day)
            day -= timedelta(days=1)
        trading_days.sort()
        for index, day in enumerate(trading_days):
            for code in codes:
                conn.execute(
                    "INSERT INTO daily_quote(code,trade_date,open,close,high,low,volume,amount,amplitude,pct_change,turnover)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (code, day.isoformat(), 49 + index, 50 + index, 52 + index, 48 + index,
                     1e6, 1e9, 5.0, 2.0, 1.5),
                )
                conn.execute(
                    "INSERT INTO daily_quote_lineage(code,trade_date,ohlcv_source,price_adjustment,derived_status)"
                    " VALUES(?,?,?,?,?)",
                    (code, day.isoformat(), "腾讯历史 qfq", "qfq", "derived_from_prior_close"),
                )

        # 未来数据：必须不进任何证据包
        future = (as_of_date + timedelta(days=1)).isoformat()
        conn.execute("INSERT INTO daily_quote(code,trade_date,close) VALUES('600519',?,999)", (future,))
        conn.execute(
            "INSERT INTO stock_news(code,title,publish_time,source,url) VALUES('600519','未来新闻',?,?,?)",
            ("2026-08-05 10:00:00", "x", "url/600519/future"),
        )
        conn.commit()
    finally:
        conn.close()
    return codes


def build_and_register_all(conn, codes, *, as_of: str = "2026-08-03", generated_at: str = "2026-08-03 20:00:00"):
    """为全部代码构建证据包并幂等登记；返回 {code: BuiltPacket}。"""
    from astock.llm import build_stock_packet, register_packet

    packets = {}
    with conn:
        for code in codes:
            built = build_stock_packet(conn, code=code, evidence_as_of=as_of, generated_at=generated_at)
            register_packet(
                conn,
                code=code,
                evidence_as_of=as_of,
                canonical_json_text=built.canonical_json,
                canonical_hash=built.canonical_hash,
            )
            packets[code] = built
    return packets


def make_payload(codes, packets, *, agent: str, run_key: str, evidence_as_of: str = "2026-08-03") -> dict:
    """构造一个协议合法的 llm-rating-v1 对象；evidence 引用取自真实 packet。"""
    analyses = []
    for code in codes:
        packet = packets[code].packet
        fin_evidence_id = packet["sections"]["financial_observation"]["evidence_id"]
        analyses.append({
            "code": code,
            "evidence_packet_sha256": packets[code].canonical_hash,
            "overall_direction": "long" if code != "600519" else "watch",
            "thesis": "龙头稳增",
            "bear_case": "估值偏高",
            "catalysts": ["行业回暖"],
            "risks": ["政策风险"],
            "entry_condition": "突破平台",
            "invalidation_condition": "跌破止损",
            "exit_condition": "达到目标位",
            "max_position_pct": 5,
            "forecasts": [
                {"horizon_days": 5, "direction": "up", "expected_return_low_pct": 1,
                 "expected_return_high_pct": 3, "confidence": 0.6},
                {"horizon_days": 20, "direction": "up", "expected_return_low_pct": 3,
                 "expected_return_high_pct": 8, "confidence": 0.5},
                {"horizon_days": 60, "direction": "up", "expected_return_low_pct": 5,
                 "expected_return_high_pct": 15, "confidence": 0.4},
            ],
            "evidence_references": [
                {"evidence_id": f"quote:{code}:{evidence_as_of}", "claim": "收盘价"},
                {"evidence_id": fin_evidence_id, "claim": "ROE"},
            ],
        })
    return {
        "schema_version": "llm-rating-v1",
        "run_key": run_key,
        "agent_name": agent,
        "provider": "anthropic",
        "model_name": "claude-sonnet-5",
        "model_version": "2026-08",
        "prompt_version": "prompt-v1",
        "evidence_as_of": evidence_as_of,
        "generated_at": "2026-08-03 22:00:00",
        "scope_codes": codes,
        "analyses": analyses,
    }
