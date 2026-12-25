"""
mcp_server.py - 把A股数据库暴露成MCP工具，供Claude Desktop / Claude Code等大模型客户端调用

这是"让大模型分析股票"的落地方式：大模型本身不存数据，而是通过工具调用(function calling)
向这个MCP server要数据，自己再做综合分析。这跟你在Java里做的事情本质一样——
定义几个接口方法，暴露给调用方，只不过"调用方"从另一个后端服务变成了大模型。

安装：
    pip install mcp

本地测试：
    mcp dev mcp_server.py

接入Claude Desktop：编辑 claude_desktop_config.json，加入：
{
  "mcpServers": {
    "a-stock-db": {
      "command": "python",
      "args": ["/绝对路径/a_stock_db/mcp_server.py"]
    }
  }
}
重启Claude Desktop后，就可以直接对Claude说"帮我看看600519这只股票的评级"，
Claude会自动调用下面这几个工具函数取数据。
"""

import hashlib
import json
import re
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path

from mcp.server.fastmcp import FastMCP

_SRC_DIR = Path(__file__).resolve().parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from astock.config import database_path, schema_path
from astock.sources.fuyao import export_gemini_brief
from astock.sources.fuyao_prod import default_prod_db_path

mcp = FastMCP("a-stock-db")


@contextmanager
def _open_readonly_conn():
    """以 SQLite 引擎级只读模式（mode=ro + query_only=ON）打开数据库连接，杜绝任何写操作。"""
    db_file = database_path()
    if not db_file.is_file():
        raise FileNotFoundError(f"数据库不存在：{db_file}")
    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    try:
        yield conn
    finally:
        conn.close()

# 只允许以 SELECT / WITH 开头的只读查询，其他一律拒绝——
# 这一层校验类似Java里给某个接口加 @PreAuthorize 或者SQL防火墙，
# 防止大模型"手滑"生成一条DELETE/DROP把数据库删了。
_READONLY_PATTERN = re.compile(r"^\s*(SELECT|WITH)\b", re.IGNORECASE)
_FORBIDDEN_PATTERN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|ATTACH|PRAGMA)\b", re.IGNORECASE
)


@mcp.tool()
def get_schema() -> str:
    """
    返回数据库的表结构定义（schema.sql原文）。
    大模型在写SQL之前应该先调用这个工具了解有哪些表、哪些字段，
    这是实现"text-to-SQL"的关键一步——不给schema，模型只能瞎猜字段名。
    """
    return schema_path().read_text(encoding="utf-8")


@mcp.tool()
def run_sql(query: str) -> list:
    """
    执行一条只读SQL查询（SELECT/WITH），返回结果列表。
    这是给大模型的"text-to-SQL"入口：模型根据 get_schema() 拿到的表结构，
    自己拼SQL来回答"ROE最高的10只消费股是哪些"这类灵活问题，
    不需要为每一种问法都单独写一个工具函数。
    query: 只读SQL语句，禁止 INSERT/UPDATE/DELETE/DROP/ALTER 等写操作
    """
    if not _READONLY_PATTERN.match(query):
        return [{"error": "只允许 SELECT 或 WITH 开头的只读查询"}]
    if _FORBIDDEN_PATTERN.search(query):
        return [{"error": "查询中包含不允许的关键字（写操作/DDL）"}]

    with _open_readonly_conn() as conn:
        try:
            rows = conn.execute(query).fetchmany(500)  # 限制最多返回500行，避免一次性拖爆上下文
        except Exception as e:
            return [{"error": f"SQL执行失败: {e}"}]
    return [dict(r) for r in rows]


@mcp.tool()
def get_stock_snapshot(code: str) -> dict:
    """
    获取某只股票的完整快照：基本信息 + 最新一条行情 + 最新一条财务指标 + 最新评级。
    code: 股票代码，如 600519
    """
    with _open_readonly_conn() as conn:
        basic = conn.execute("SELECT * FROM stock_basic WHERE code=?", (code,)).fetchone()
        if not basic:
            return {"error": f"数据库中没有股票 {code}，请先跑 fetch_basic.py 更新基本信息表"}

        quote = conn.execute(
            "SELECT * FROM daily_quote WHERE code=? ORDER BY trade_date DESC LIMIT 1", (code,)
        ).fetchone()
        quote_lineage = None
        if quote:
            quote_lineage = conn.execute(
                "SELECT * FROM daily_quote_lineage WHERE code=? AND trade_date=?",
                (code, quote["trade_date"]),
            ).fetchone()
        fin = conn.execute(
            "SELECT * FROM financial_indicator WHERE code=? ORDER BY report_date DESC LIMIT 1", (code,)
        ).fetchone()
        rating = conn.execute(
            "SELECT * FROM stock_rating WHERE code=? ORDER BY rate_date DESC LIMIT 1", (code,)
        ).fetchone()
        capital_flow = conn.execute(
            "SELECT *, '东方财富资金流明细' AS source FROM capital_flow "
            "WHERE code=? ORDER BY trade_date DESC LIMIT 1",
            (code,),
        ).fetchone()
        capital_flow_summary = None
        if not capital_flow:
            capital_flow_summary = conn.execute(
                "SELECT * FROM capital_flow_summary WHERE code=? "
                "ORDER BY trade_date DESC LIMIT 1",
                (code,),
            ).fetchone()
        market_snapshot = conn.execute(
            "SELECT * FROM market_snapshot WHERE code=? ORDER BY trade_date DESC, quote_time DESC LIMIT 1",
            (code,),
        ).fetchone()

    return {
        "basic": dict(basic),
        "latest_quote": dict(quote) if quote else None,
        "latest_quote_lineage": dict(quote_lineage) if quote_lineage else None,
        "latest_financial": dict(fin) if fin else None,
        "latest_rating": dict(rating) if rating else None,
        "latest_capital_flow": (
            dict(capital_flow) if capital_flow else dict(capital_flow_summary) if capital_flow_summary else None
        ),
        "latest_market_snapshot": dict(market_snapshot) if market_snapshot else None,
    }


@mcp.tool()
def screen_stocks(min_score: float = 60, limit: int = 20) -> list:
    """
    按最新一次评级的综合得分筛选股票，返回得分从高到低排序的列表。
    min_score: 最低综合得分（0-100），默认60分（对应B档以上）
    limit: 最多返回多少条，默认20条
    """
    with _open_readonly_conn() as conn:
        latest_date = conn.execute("SELECT MAX(rate_date) AS d FROM stock_rating").fetchone()["d"]
        if not latest_date:
            return [{"error": "还没有评级数据，请先跑 rate_stocks.py"}]

        rows = conn.execute(
            """
            SELECT r.code, b.name, r.total_score, r.rating, r.value_score, r.momentum_score, r.quality_score
            FROM stock_rating r
            JOIN stock_basic b ON b.code = r.code
            WHERE r.rate_date = ? AND r.total_score >= ?
            ORDER BY r.total_score DESC
            LIMIT ?
            """,
            (latest_date, min_score, limit),
        ).fetchall()
    return [dict(r) for r in rows]


@mcp.tool()
def get_price_history(code: str, days: int = 30) -> list:
    """获取某只股票最近N个交易日的行情，用于大模型自己分析走势"""
    with _open_readonly_conn() as conn:
        rows = conn.execute(
            "SELECT trade_date, open, close, high, low, volume, pct_change FROM daily_quote "
            "WHERE code=? ORDER BY trade_date DESC LIMIT ?",
            (code, days),
        ).fetchall()
    return [dict(r) for r in rows][::-1]  # 按时间正序返回，方便看走势


@mcp.tool()
def get_stock_news(code: str, limit: int = 10) -> list:
    """获取某只股票最近的新闻标题，用于给大模型补充"为什么"这类量化数据回答不了的背景信息"""
    with _open_readonly_conn() as conn:
        rows = conn.execute(
            "SELECT title, publish_time, source, url FROM stock_news WHERE code=? "
            "ORDER BY publish_time DESC LIMIT ?",
            (code, limit),
        ).fetchall()
    return [dict(r) for r in rows]


@mcp.tool()
def get_stock_notices(code: str, limit: int = 10) -> list:
    """获取某只股票最近的官方公告（source='同花顺公告'）"""
    with _open_readonly_conn() as conn:
        rows = conn.execute(
            "SELECT title, publish_time, source, url FROM stock_news "
            "WHERE code=? AND source='同花顺公告' "
            "ORDER BY publish_time DESC, id DESC LIMIT ?",
            (code, limit),
        ).fetchall()
    return [dict(r) for r in rows]


@mcp.tool()
def get_gemini_brief(codes: str, as_of: str = "") -> str:
    """按逗号分隔的股票代码生成供盘后分析直接读取的只读 Markdown 简报"""
    code_list = [item.strip() for item in codes.split(",") if item.strip()]
    if not code_list:
        return "错误：codes 不能为空"
    with _open_readonly_conn() as conn:
        return export_gemini_brief(conn, code_list, as_of=as_of.strip() or None)


@mcp.tool()
def get_prod_brief() -> str:
    """读取最近一次通过生产数据质量门禁原子发布的股票分析报告（严格校验 latest.json 清单及 MD+JSON 双文件 SHA-256）"""
    prod_dir = (Path(__file__).resolve().parent / "reports" / "prod").resolve()
    manifest_path = prod_dir / "latest.json"
    if not manifest_path.is_file():
        return "错误：尚未存在已提交发布的 latest.json 清单，拒绝读取未提交报告；请先运行 fuyao_prod_sync.py"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        md_file = manifest.get("md_file")
        expected_md_sha = manifest.get("md_sha256")
        json_file = manifest.get("json_file")
        expected_json_sha = manifest.get("json_sha256")
        if not md_file or not expected_md_sha or not json_file or not expected_json_sha:
            return "错误：latest.json 清单缺少 md_file/md_sha256/json_file/json_sha256 必填字段"

        md_path = (prod_dir / str(md_file)).resolve()
        json_path = (prod_dir / str(json_file)).resolve()
        if not md_path.is_relative_to(prod_dir) or not json_path.is_relative_to(prod_dir):
            return "错误：latest.json 清单路径越界，已拒绝读取"

        if not md_path.is_file():
            return f"错误：latest.json 指向的报告文件不存在（{md_file}）"
        if not json_path.is_file():
            return f"错误：latest.json 指向的 JSON 文件不存在（{json_file}）"

        md_bytes = md_path.read_bytes()
        actual_md_sha = hashlib.sha256(md_bytes).hexdigest()
        if actual_md_sha != expected_md_sha:
            return f"错误：报告文件摘要校验失败（{md_file}，expected={expected_md_sha[:12]}, actual={actual_md_sha[:12]}）"

        json_bytes = json_path.read_bytes()
        actual_json_sha = hashlib.sha256(json_bytes).hexdigest()
        if actual_json_sha != expected_json_sha:
            return f"错误：JSON 文件摘要校验失败（{json_file}，expected={expected_json_sha[:12]}, actual={actual_json_sha[:12]}）"

        return md_bytes.decode("utf-8")
    except (OSError, ValueError, TypeError) as exc:
        return f"错误：读取 latest.json 清单失败（{exc}）"


@mcp.tool()
def get_stock_concepts(code: str) -> list:
    """获取某只股票所属的概念/题材板块标签（如"白酒""AI应用"），用于同类对比和题材归因分析"""
    with _open_readonly_conn() as conn:
        rows = conn.execute(
            "SELECT concept_name, source FROM stock_concept WHERE code=?", (code,)
        ).fetchall()
    return [dict(r) for r in rows]


if __name__ == "__main__":
    mcp.run()
