"""
fetch_enrich.py - 补充增强数据：市值/PE/PB/换手率 + 个股资金流 + 板块概念归属

端点来自开源项目 https://github.com/simonlin1212/a-stock-data 的 SKILL.md（Apache 2.0），
实测在本环境可用（2026-07-14 验证）：
  1. 腾讯财经 qt.gtimg.cn 批量行情 → 更新 stock_basic 的股本字段（用市值/现价折算）+
     当天 daily_quote 的 turnover/amount
  2. 东财 push2his fflow 资金流120日 → 写入 capital_flow 表
  3. 东财 push2 slist 板块归属 → 写入 stock_concept + 更新 stock_basic.industry

东财防封（来自该项目实测数据）：每秒>5次/1分钟≥200次会被临时封IP，
所有东财请求之间 sleep ≥1秒 + 随机抖动，务必串行调用。
push2 系对部分住宅IP有间歇性连接级风控（表现为连接重置），失败时隔几分钟重试即可，
不是代码问题。

用法：
    python fetch_enrich.py --codes 300700,688981          # 指定股票
    python fetch_enrich.py                                 # 默认热门股池（不建议全市场跑，东财会封）
"""

from __future__ import annotations

import argparse
import json
import time
import random
import urllib.request
from datetime import datetime
from pathlib import Path

import requests

from db import get_conn, init_db, log_fetch

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
TENCENT_BATCH_SIZE = 50


def load_hot_pool(path: Path | None = None) -> list[str]:
    """读取 config/hot_pool.json 的 25 只热门池，保留配置顺序。

    OPS-001 单一来源：fetch_enrich、热门池日报与 hot_pool_daily 共用该配置，
    不再各自复制列表。fail-closed：重复代码、非法代码显式报错，绝不静默去重，
    防止"以为维护 25 只、实际被去重成更少"的运营风险。
    """
    path = path or Path(__file__).resolve().parents[1] / "config" / "hot_pool.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    codes = data.get("codes")
    if not isinstance(codes, list) or not codes:
        raise ValueError(f"{path.name} 必须包含非空 codes 数组")
    if any(not isinstance(code, str) or not code.isdigit() or len(code) != 6 for code in codes):
        raise ValueError(f"{path.name} 中的热门池代码必须是 6 位数字字符串")
    if len(codes) != len(set(codes)):
        raise ValueError(f"{path.name} 包含重复代码，拒绝加载（不得静默去重）")
    return list(codes)


# 默认热门股池（用户自选股 + 代表性样本股）。单一来源为 config/hot_pool.json。
DEFAULT_POOL = load_hot_pool()

_last_em_call = [0.0]


def _em_throttle(min_interval=1.2):
    """东财全局节流：距上次调用不足 min_interval 秒则等待，加随机抖动"""
    elapsed = time.time() - _last_em_call[0]
    wait = min_interval - elapsed + random.uniform(0.1, 0.5)
    if wait > 0:
        time.sleep(wait)
    _last_em_call[0] = time.time()


# ── 1. 腾讯批量行情 ──────────────────────────────────────────

def _tencent_prefix(code: str) -> str:
    """腾讯行情市场前缀：北交所的 4/8 开头代码不能误当深市。"""
    if code.startswith(("6", "9")):
        return f"sh{code}"
    if code.startswith(("4", "8")):
        return f"bj{code}"
    return f"sz{code}"


def _as_float(value: str):
    try:
        return float(value) if value not in ("", "-") else None
    except (TypeError, ValueError):
        return None


def tencent_quote(codes, batch_size=TENCENT_BATCH_SIZE):
    """批量拉取腾讯实时行情；自动分批以避免全市场 URL 过长。"""
    result = {}
    for start in range(0, len(codes), batch_size):
        batch = codes[start:start + batch_size]
        url = "https://qt.gtimg.cn/q=" + ",".join(_tencent_prefix(code) for code in batch)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = resp.read().decode("gbk", errors="ignore")
        for line in data.strip().split(";"):
            if not line.strip() or "=" not in line or '"' not in line:
                continue
            key = line.split("=")[0].split("_")[-1]
            vals = line.split('"')[1].split("~")
            if len(vals) < 53:
                continue
            code = key[2:]
            result[code] = {
                "name": vals[1],
                "price": _as_float(vals[3]),
                "last_close": _as_float(vals[4]),
                "open": _as_float(vals[5]),
                "volume": _as_float(vals[6]),
                "date": vals[30][:8] if vals[30] else None,  # yyyymmddHHMMSS
                "change": _as_float(vals[31]),
                "pct_change": _as_float(vals[32]),
                "high": _as_float(vals[33]),
                "low": _as_float(vals[34]),
                "amount_wan": _as_float(vals[37]),
                "turnover_pct": _as_float(vals[38]),
                "pe_ttm": _as_float(vals[39]),
                "amplitude": _as_float(vals[43]),
                "mcap_yi": _as_float(vals[44]),
                "float_mcap_yi": _as_float(vals[45]),
                "pb": _as_float(vals[46]),
            }
    return result


def enrich_basic_and_quote(codes):
    """用腾讯行情补股本及最新交易日的完整行情字段。"""
    q = tencent_quote(codes)
    n_basic = n_quote = n_snapshot = invalid_float_share = 0
    with get_conn() as conn:
        for code, v in q.items():
            if v["price"] and v["mcap_yi"]:
                total_share = v["mcap_yi"] * 1e8 / v["price"]
                float_share = v["float_mcap_yi"] * 1e8 / v["price"] if v["float_mcap_yi"] else None
                # 腾讯部分 A/H 双重上市股票的流通市值口径会大于总市值，不能写出
                # “流通股本 > 总股本”的错误数据；保留总股本，流通股本留空等待更可靠来源。
                if float_share and float_share > total_share * 1.02:
                    float_share = None
                    invalid_float_share += 1
                conn.execute(
                    "UPDATE stock_basic SET total_share=?, float_share=?, update_time=? WHERE code=?",
                    (total_share, float_share, datetime.now().strftime("%Y-%m-%d %H:%M:%S"), code),
                )
                n_basic += 1
            if v["date"]:
                trade_date = f"{v['date'][:4]}-{v['date'][4:6]}-{v['date'][6:8]}"
                total_market_cap = v["mcap_yi"] * 1e8 if v["mcap_yi"] is not None else None
                float_market_cap = v["float_mcap_yi"] * 1e8 if v["float_mcap_yi"] is not None else None
                # 与上面的流通股本校验一致：跨市场口径会造成流通市值大于总市值，不能当作 A 股流通市值使用。
                if total_market_cap and float_market_cap and float_market_cap > total_market_cap * 1.02:
                    float_market_cap = None
                amount = v["amount_wan"] * 1e4 if v["amount_wan"] is not None else None
                turnover = v["turnover_pct"]
                # This field group is atomic: an incomplete snapshot must not
                # erase historical values or falsely claim Tencent lineage.
                if amount is not None and turnover is not None:
                    cur = conn.execute(
                        "UPDATE daily_quote SET amount=?, turnover=? WHERE code=? AND trade_date=?",
                        (amount, turnover, code, trade_date),
                    )
                    n_quote += cur.rowcount
                else:
                    cur = None
                if cur is not None and cur.rowcount:
                    conn.execute("""
                        INSERT INTO daily_quote_lineage (code,trade_date,amount_turnover_source,amount_turnover_fetched_at)
                        VALUES (?,?,'腾讯 qt.gtimg.cn',datetime('now','localtime'))
                        ON CONFLICT(code,trade_date) DO UPDATE SET amount_turnover_source=excluded.amount_turnover_source,amount_turnover_fetched_at=excluded.amount_turnover_fetched_at
                    """, (code, trade_date))
                cur = conn.execute(
                    """
                    INSERT INTO market_snapshot
                        (code, trade_date, quote_time, close, pe_ttm, pb,
                         total_market_cap, float_market_cap, turnover, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code, trade_date, source) DO UPDATE SET
                        quote_time=excluded.quote_time, close=excluded.close,
                        pe_ttm=excluded.pe_ttm, pb=excluded.pb,
                        total_market_cap=excluded.total_market_cap,
                        float_market_cap=excluded.float_market_cap,
                        turnover=excluded.turnover, fetched_at=datetime('now', 'localtime')
                    """,
                    (
                        code, trade_date, v["date"], v["price"], v["pe_ttm"], v["pb"],
                        total_market_cap, float_market_cap,
                        v["turnover_pct"], "腾讯 qt.gtimg.cn",
                    ),
                )
                n_snapshot += cur.rowcount
    print(
        f"腾讯行情: stock_basic 股本更新 {n_basic} 只, daily_quote 换手/成交额更新 {n_quote} 条"
        f"，market_snapshot 估值快照更新 {n_snapshot} 条，跳过异常流通股本 {invalid_float_share} 只"
    )
    return q


# ── 2. 东财资金流120日 ──────────────────────────────────────

def stock_fund_flow_120d(code):
    _em_throttle()
    market_code = 1 if code.startswith("6") else 0
    url = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
    params = {
        "secid": f"{market_code}.{code}",
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
        "lmt": "120",
    }
    headers = {"User-Agent": UA, "Referer": "https://quote.eastmoney.com/", "Origin": "https://quote.eastmoney.com"}
    r = requests.get(url, params=params, headers=headers, timeout=15)
    d = r.json()
    klines = d.get("data", {}).get("klines", [])
    rows = []
    for line in klines:
        parts = line.split(",")
        if len(parts) >= 7:
            rows.append((
                code, parts[0],
                float(parts[1]) if parts[1] != "-" else None,  # main
                float(parts[2]) if parts[2] != "-" else None,  # small
                float(parts[3]) if parts[3] != "-" else None,  # mid
                float(parts[4]) if parts[4] != "-" else None,  # large
                float(parts[5]) if parts[5] != "-" else None,  # super/max
            ))
    return rows


def sina_fund_flow_backup(code, days=120):
    """a-stock-data 的新浪备用源：日级总净流入与 r0 大单口径。"""
    prefix = "sh" if code.startswith(("6", "9")) else "bj" if code.startswith(("4", "8")) else "sz"
    url = (
        "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
        "MoneyFlow.ssl_qsfx_zjlrqs"
    )
    params = {"page": 1, "num": days, "sort": "opendate", "asc": 0, "daima": f"{prefix}{code}"}
    response = requests.get(
        url,
        params=params,
        headers={"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"},
        timeout=15,
    )
    response.raise_for_status()
    data = json.loads(response.text)
    rows = []
    for item in data:
        trade_date = item.get("opendate")
        if not trade_date:
            continue
        rows.append((
            code, trade_date,
            _as_float(item.get("trade")),
            _as_float(item.get("netamount")),
            _as_float(item.get("r0_net")),
            _as_float(item.get("turnover")),
            "新浪资金流备用",
        ))
    return rows


def save_fund_flow_summary(rows):
    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO capital_flow_summary
                (code, trade_date, close, net_inflow, large_order_inflow, turnover, source)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code, trade_date, source) DO UPDATE SET
                close=excluded.close, net_inflow=excluded.net_inflow,
                large_order_inflow=excluded.large_order_inflow,
                turnover=excluded.turnover, fetched_at=datetime('now', 'localtime')
            """,
            rows,
        )


def fetch_capital_flow(codes):
    total = fallback_total = 0
    for i, code in enumerate(codes, 1):
        try:
            rows = stock_fund_flow_120d(code)
            with get_conn() as conn:
                conn.executemany(
                    """
                    INSERT INTO capital_flow (code, trade_date, main_net_inflow, sm_net_inflow, mid_net_inflow, lg_net_inflow, max_net_inflow)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code, trade_date) DO UPDATE SET
                        main_net_inflow=excluded.main_net_inflow, sm_net_inflow=excluded.sm_net_inflow,
                        mid_net_inflow=excluded.mid_net_inflow, lg_net_inflow=excluded.lg_net_inflow,
                        max_net_inflow=excluded.max_net_inflow
                    """,
                    rows,
                )
            total += len(rows)
            log_fetch("capital_flow", code, "success", f"{len(rows)} rows")
            print(f"[{i}/{len(codes)}] {code} 资金流 {len(rows)} 天")
        except Exception as e:
            # 东财 push2his 的连接级风控是已知问题，立即切换 a-stock-data 的新浪备用源。
            try:
                backup_rows = sina_fund_flow_backup(code)
                save_fund_flow_summary(backup_rows)
                fallback_total += len(backup_rows)
                log_fetch("capital_flow_summary", code, "success", f"新浪备用 {len(backup_rows)} rows; 东财失败: {e}")
                print(f"[{code}] 东财资金流失败，新浪备用写入 {len(backup_rows)} 天")
            except Exception as backup_error:
                log_fetch("capital_flow", code, "failed", f"东财: {e}; 新浪备用: {backup_error}")
                print(f"[{code}] 资金流抓取失败: 东财={e}; 新浪备用={backup_error}")
    print(f"东财资金流写入 {total} 条；新浪备用写入 {fallback_total} 条")


# ── 3. 东财板块归属 ─────────────────────────────────────────

def stock_boards(code):
    _em_throttle()
    market_code = 1 if code.startswith("6") else 0
    url = "https://push2.eastmoney.com/api/qt/slist/get"
    params = {
        "spt": 3, "fields": "f14,f12,f13", "secid": f"{market_code}.{code}",
        "pn": 1, "np": 1, "pz": 50, "fltt": 2, "invt": 2,
    }
    headers = {"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}
    r = requests.get(url, params=params, headers=headers, timeout=15)
    d = r.json()
    diff = d.get("data", {}).get("diff", [])
    if isinstance(diff, dict):
        diff = diff.values()
    return [(x.get("f12"), x.get("f14")) for x in diff if x.get("f14")]


def fetch_boards(codes):
    n_concept = n_industry = 0
    for i, code in enumerate(codes, 1):
        try:
            boards = stock_boards(code)
            if not boards:
                continue
            rows = [(code, bk, name, "东方财富slist") for bk, name in boards]
            with get_conn() as conn:
                conn.executemany(
                    """
                    INSERT INTO stock_concept (code, concept_code, concept_name, source)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(code, concept_code) DO UPDATE SET concept_name=excluded.concept_name
                    """,
                    rows,
                )
                # slist 返回顺序里第一个通常是所属行业板块（如"煤炭"），用它填 industry。
                # 这是启发式，不保证百分百准确，但比空着强。
                conn.execute("UPDATE stock_basic SET industry=? WHERE code=?", (boards[0][1], code))
            n_concept += len(rows)
            n_industry += 1
            log_fetch("stock_boards", code, "success", f"{len(rows)} boards")
            print(f"[{i}/{len(codes)}] {code} 板块 {len(rows)} 个, 行业={boards[0][1]}")
        except Exception as e:
            log_fetch("stock_boards", code, "failed", str(e))
            print(f"[{code}] 板块抓取失败: {e}")
    print(f"板块共写入 {n_concept} 条, 行业字段更新 {n_industry} 只")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--codes", type=str, default="")
    parser.add_argument("--all-basic", action="store_true", help="全市场只补腾讯行情、股本和换手率，不请求东方财富")
    parser.add_argument("--skip-flow", action="store_true", help="跳过资金流（东财接口，容易触发风控时用）")
    parser.add_argument("--skip-boards", action="store_true", help="跳过板块归属")
    args = parser.parse_args()

    init_db()

    if args.codes:
        codes = args.codes.split(",")
    elif args.all_basic:
        with get_conn() as conn:
            codes = [row[0] for row in conn.execute("SELECT code FROM stock_basic ORDER BY code")]
    else:
        codes = DEFAULT_POOL

    print(f"=== 第1步：腾讯行情补市值/换手率（{len(codes)}只，批量1次请求）===")
    enrich_basic_and_quote(codes)

    if not args.skip_flow and not args.all_basic:
        print(f"\n=== 第2步：东财资金流120日（串行限流，约{len(codes) * 1.5:.0f}秒）===")
        fetch_capital_flow(codes)

    if not args.skip_boards and not args.all_basic:
        print(f"\n=== 第3步：东财板块归属（串行限流）===")
        fetch_boards(codes)
