"""统一证据包构建器（完全离线，严格时间截面）。

禁止直接复用 ``llm_rating.get_stock_context``——它不是严格历史截面：不按
``evidence_as_of`` 过滤未来数据、不展示分项数据日期、不含血缘与 evidence_id。
本模块只读库、不抓取、不调用 LLM、不运行规则评级。

设计约定：
- ``evidence_as_of`` 之前（含）最近 60 个本地交易日 OHLCV + 血缘；
- 财务观察合格条件与评级引擎一致：``date(disclosure_date) < as_of`` 且
  ``date(first_observed_at) < as_of``（等于截面当天不可用，杜绝未来泄漏）；
- 估值快照/资金流/新闻/规则评级均严格取"截面及之前"；
- 概念标签明示 ``point_in_time=false``；规则评级明示 ``role=baseline_not_final_rating``；
- 每个可引用项都有稳定 ``evidence_id``；各类数据日期在 ``data_dates`` 分开展示；
- 单股缺数据仍生成包并写入 ``missing_data[]``；配置/库/表非法时整批 fail-closed。
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime

from .canonical import canonical_hash, canonical_json

PACKET_SCHEMA_VERSION = "llm-evidence-packet-v1"

REQUIRED_TABLES = (
    "stock_basic", "daily_quote", "daily_quote_lineage", "financial_observation",
    "market_snapshot", "capital_flow", "capital_flow_summary",
    "stock_news", "stock_concept", "stock_rating",
)


class PacketBuildError(RuntimeError):
    """证据包构建失败（配置/库/表非法），整批关闭失败。"""


@dataclasses.dataclass(frozen=True)
class BuiltPacket:
    """一份完整 packet（含 generated_at/canonical_sha256）与仅内容部分的哈希证据。"""

    packet: dict
    canonical_json: str
    canonical_hash: str


def now_local() -> str:
    return datetime.now().replace(microsecond=0).isoformat(sep=" ")


def _validate_as_of(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError) as error:
        raise PacketBuildError(f"evidence_as_of 必须是 YYYY-MM-DD：{value!r}") from error


def assert_required_tables(conn) -> None:
    existing = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing = [name for name in REQUIRED_TABLES if name not in existing]
    if missing:
        raise PacketBuildError(f"数据库缺少证据包所需表：{', '.join(missing)}")


def _parse_news_time(value) -> str | None:
    """宽容解析新闻发布时间并归一化；解析不了返回 None（该条不入包）。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).isoformat(sep=" ")
        except ValueError:
            continue
    return None


def _build_quotes(conn, code: str, as_of: str) -> list[dict]:
    rows = conn.execute(
        """
        SELECT q.trade_date, q.open, q.close, q.high, q.low, q.volume, q.amount,
               q.amplitude, q.pct_change, q.turnover,
               l.ohlcv_source, l.price_adjustment, l.derived_source,
               l.previous_trade_date, l.derived_status, l.amount_turnover_source
        FROM daily_quote q
        LEFT JOIN daily_quote_lineage l ON l.code = q.code AND l.trade_date = q.trade_date
        WHERE q.code = ? AND q.trade_date <= ?
        ORDER BY q.trade_date DESC
        LIMIT 60
        """,
        (code, as_of),
    ).fetchall()
    entries = [
        {
            "evidence_id": f"quote:{code}:{row['trade_date']}",
            "trade_date": row["trade_date"],
            "open": row["open"], "close": row["close"], "high": row["high"],
            "low": row["low"], "volume": row["volume"], "amount": row["amount"],
            "amplitude": row["amplitude"], "pct_change": row["pct_change"],
            "turnover": row["turnover"],
            "lineage": {
                "ohlcv_source": row["ohlcv_source"],
                "price_adjustment": row["price_adjustment"],
                "derived_source": row["derived_source"],
                "previous_trade_date": row["previous_trade_date"],
                "derived_status": row["derived_status"],
                "amount_turnover_source": row["amount_turnover_source"],
            },
        }
        for row in reversed(rows)
    ]
    return entries


def _build_financial(conn, code: str, as_of: str) -> dict | None:
    row = conn.execute(
        """
        SELECT observation_id, report_date, disclosure_date, first_observed_at,
               date_quality, date_source, data_source,
               revenue, net_profit, eps, roe, debt_ratio, gross_margin
        FROM financial_observation
        WHERE code = ?
          AND date(disclosure_date) < date(?)
          AND date(first_observed_at) < date(?)
        ORDER BY report_date DESC, first_observed_at DESC, observation_id DESC
        LIMIT 1
        """,
        (code, as_of, as_of),
    ).fetchone()
    if row is None:
        return None
    return {
        "evidence_id": f"financial_obs:{code}:{row['observation_id']}",
        "observation_id": row["observation_id"],
        "report_date": row["report_date"],
        "disclosure_date": row["disclosure_date"],
        "first_observed_at": row["first_observed_at"],
        "date_quality": row["date_quality"],
        "date_source": row["date_source"],
        "data_source": row["data_source"],
        "selection_rule": "disclosure_date < as_of AND first_observed_at < as_of",
        "values": {
            "revenue": row["revenue"], "net_profit": row["net_profit"],
            "eps": row["eps"], "roe": row["roe"],
            "debt_ratio": row["debt_ratio"], "gross_margin": row["gross_margin"],
        },
    }


def _build_valuation(conn, code: str, as_of: str) -> dict | None:
    row = conn.execute(
        """
        SELECT trade_date, quote_time, close, pe_ttm, pb, total_market_cap,
               float_market_cap, turnover, source
        FROM market_snapshot
        WHERE code = ? AND trade_date <= ?
        ORDER BY trade_date DESC, fetched_at DESC, id DESC
        LIMIT 1
        """,
        (code, as_of),
    ).fetchone()
    if row is None:
        return None
    return {
        "evidence_id": f"valuation:{code}:{row['trade_date']}",
        "trade_date": row["trade_date"],
        "quote_time": row["quote_time"],
        "close": row["close"],
        "pe_ttm": row["pe_ttm"],
        "pb": row["pb"],
        "total_market_cap": row["total_market_cap"],
        "float_market_cap": row["float_market_cap"],
        "turnover": row["turnover"],
        "source": row["source"],
    }


def _build_capital_flow(conn, code: str, as_of: str) -> dict[str, list[dict]]:
    eastmoney = conn.execute(
        """
        SELECT trade_date, main_net_inflow, sm_net_inflow, mid_net_inflow,
               lg_net_inflow, max_net_inflow
        FROM capital_flow
        WHERE code = ? AND trade_date <= ?
        ORDER BY trade_date DESC
        LIMIT 20
        """,
        (code, as_of),
    ).fetchall()
    sina = conn.execute(
        """
        SELECT trade_date, close, net_inflow, large_order_inflow, turnover, source
        FROM capital_flow_summary
        WHERE code = ? AND trade_date <= ?
        ORDER BY trade_date DESC
        LIMIT 20
        """,
        (code, as_of),
    ).fetchall()
    return {
        "eastmoney": [
            {
                "evidence_id": f"capital_flow:{code}:{row['trade_date']}:eastmoney",
                "trade_date": row["trade_date"],
                "main_net_inflow": row["main_net_inflow"],
                "sm_net_inflow": row["sm_net_inflow"],
                "mid_net_inflow": row["mid_net_inflow"],
                "lg_net_inflow": row["lg_net_inflow"],
                "max_net_inflow": row["max_net_inflow"],
            }
            for row in reversed(eastmoney)
        ],
        "sina": [
            {
                "evidence_id": f"capital_flow_summary:{code}:{row['trade_date']}:sina",
                "trade_date": row["trade_date"],
                "close": row["close"],
                "net_inflow": row["net_inflow"],
                "large_order_inflow": row["large_order_inflow"],
                "turnover": row["turnover"],
                "source": row["source"],
            }
            for row in reversed(sina)
        ],
    }


def _build_news(conn, code: str, as_of: str) -> list[dict]:
    rows = conn.execute(
        "SELECT id, title, publish_time, source FROM stock_news WHERE code=? ORDER BY publish_time DESC",
        (code,),
    ).fetchall()
    recent: list[dict] = []
    for row in rows:
        parsed = _parse_news_time(row["publish_time"])
        if parsed is None or parsed[:10] > as_of:
            continue
        recent.append({
            "evidence_id": f"news:{code}:{row['id']}",
            "publish_time": parsed,
            "title": row["title"],
            "source": row["source"],
        })
        if len(recent) == 10:
            break
    recent.reverse()
    return recent


def _build_concepts(conn, code: str) -> list[dict]:
    rows = conn.execute(
        "SELECT concept_code, concept_name, source FROM stock_concept WHERE code=? ORDER BY concept_code",
        (code,),
    ).fetchall()
    return [
        {
            "evidence_id": f"concept:{code}:{row['concept_code']}",
            "concept_code": row["concept_code"],
            "concept_name": row["concept_name"],
            "source": row["source"],
            "point_in_time": False,
        }
        for row in rows
    ]


def _build_rule_rating(conn, code: str, as_of: str) -> dict | None:
    row = conn.execute(
        """
        SELECT rate_date, value_score, momentum_score, quality_score, total_score, rating
        FROM stock_rating
        WHERE code = ? AND rate_date <= ?
        ORDER BY rate_date DESC
        LIMIT 1
        """,
        (code, as_of),
    ).fetchone()
    if row is None:
        return None
    return {
        "evidence_id": f"rule_rating:{code}:{row['rate_date']}",
        "role": "baseline_not_final_rating",
        "rate_date": row["rate_date"],
        "rating": row["rating"],
        "total_score": row["total_score"],
        "value_score": row["value_score"],
        "momentum_score": row["momentum_score"],
        "quality_score": row["quality_score"],
    }


def build_stock_packet(
    conn,
    *,
    code: str,
    evidence_as_of: str,
    schema_version: str = PACKET_SCHEMA_VERSION,
    generated_at: str | None = None,
) -> BuiltPacket:
    """为单只股票构建一份严格时间截面证据包（只读，不写库）。"""
    as_of = _validate_as_of(evidence_as_of)
    basic = conn.execute("SELECT * FROM stock_basic WHERE code=?", (code,)).fetchone()
    if basic is None:
        raise PacketBuildError(f"stock_basic 中不存在代码 {code}")

    quotes = _build_quotes(conn, code, as_of)
    financial = _build_financial(conn, code, as_of)
    valuation = _build_valuation(conn, code, as_of)
    capital_flow = _build_capital_flow(conn, code, as_of)
    news = _build_news(conn, code, as_of)
    concepts = _build_concepts(conn, code)
    rule_rating = _build_rule_rating(conn, code, as_of)

    missing_data: list[str] = []
    if not quotes:
        missing_data.append("quotes_60d")
    if financial is None:
        missing_data.append("financial_observation")
    if valuation is None:
        missing_data.append("valuation_snapshot")
    if not capital_flow["eastmoney"]:
        missing_data.append("capital_flow_eastmoney")
    if not capital_flow["sina"]:
        missing_data.append("capital_flow_sina")
    if not news:
        missing_data.append("news")
    if not concepts:
        missing_data.append("concepts")
    if rule_rating is None:
        missing_data.append("rule_rating")

    sections = {
        "basic": {
            "code": basic["code"],
            "name": basic["name"],
            "market": basic["market"],
            "industry": basic["industry"],
            "list_date": basic["list_date"],
        },
        "quotes_60d": {
            "from": quotes[0]["trade_date"] if quotes else None,
            "to": quotes[-1]["trade_date"] if quotes else None,
            "count": len(quotes),
            "rows": quotes,
        },
        "financial_observation": financial,
        "valuation_snapshot": valuation,
        "capital_flow": capital_flow,
        "news": news,
        "concepts": concepts,
        "rule_rating": rule_rating,
    }

    data_dates = {
        "quotes_as_of": quotes[-1]["trade_date"] if quotes else None,
        "financial_disclosure_date": financial["disclosure_date"] if financial else None,
        "financial_first_observed_at": financial["first_observed_at"] if financial else None,
        "valuation_as_of": valuation["trade_date"] if valuation else None,
        "capital_flow_eastmoney_as_of": (
            capital_flow["eastmoney"][-1]["trade_date"] if capital_flow["eastmoney"] else None
        ),
        "capital_flow_sina_as_of": (
            capital_flow["sina"][-1]["trade_date"] if capital_flow["sina"] else None
        ),
        "news_as_of": news[-1]["publish_time"] if news else None,
        "rule_rating_as_of": rule_rating["rate_date"] if rule_rating else None,
        "concepts_are_point_in_time": False,
    }

    content = {
        "schema_version": schema_version,
        "packet_type": "stock_evidence",
        "code": code,
        "name": basic["name"],
        "evidence_as_of": as_of,
        "data_dates": data_dates,
        "sections": sections,
        "missing_data": missing_data,
    }
    try:
        digest = canonical_hash(content)
    except ValueError as error:  # allow_nan=False：任何非有限数值都会在此失败
        raise PacketBuildError(f"证据包包含非有限数值，无法生成 canonical JSON：{error}") from error
    packet = dict(content)
    packet["canonical_sha256"] = digest
    packet["generated_at"] = generated_at or now_local()
    return BuiltPacket(packet=packet, canonical_json=canonical_json(content), canonical_hash=digest)
