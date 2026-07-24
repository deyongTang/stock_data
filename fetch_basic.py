"""
fetch_basic.py - 拉取全市场股票基本信息，写入 stock_basic 表

数据源：akshare（免费、不需要注册token，底层爬取东方财富/新浪等公开接口）
文档：https://akshare.akfamily.xyz

Java类比：
- akshare的函数调用 ≈ 调一个封装好的HTTP Client + 反序列化，返回结果是pandas的DataFrame，
  你可以把DataFrame想象成 List<Map<String,Object>>，或者一张内存里的Excel表。
- df.iterrows() 遍历每一行 ≈ for (Map<String,Object> row : list)
"""

import time
from datetime import datetime

import akshare as ak

from db import get_conn, log_fetch


def fetch_stock_basic():
    """
    获取全市场A股代码+名称+行业+总市值等信息。
    akshare的 stock_zh_a_spot_em() 一次性返回全市场快照（几千条），
    比逐个调用 stock_individual_info_em 快得多，代价是拿到的是"最新行情快照"，
    行业等字段用它来初始化基本信息表足够用。
    """
    print("正在获取全市场股票列表（akshare: stock_zh_a_spot_em）...")
    df = ak.stock_zh_a_spot_em()

    # akshare返回的列名是中文，这里做一次映射，类似DTO字段映射
    # 注意：akshare接口字段可能随版本变化，实际运行时先 print(df.columns) 核对
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    rows = []
    for _, r in df.iterrows():
        code = str(r.get("代码", "")).strip()
        if not code:
            continue
        rows.append((
            code,
            r.get("名称"),
            _guess_market(code),
            None,  # 行业字段用 stock_board_industry 单独补充，这里先留空
            None,  # 上市日期同理，需要额外接口，量大时建议分批异步补
            r.get("总市值"),
            r.get("流通市值"),
            now,
        ))

    with get_conn() as conn:
        conn.executemany(
            """
            INSERT INTO stock_basic (code, name, market, industry, list_date, total_share, float_share, update_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name=excluded.name,
                total_share=excluded.total_share,
                float_share=excluded.float_share,
                update_time=excluded.update_time
            """,
            rows,
        )
    print(f"stock_basic 写入/更新 {len(rows)} 条")
    log_fetch("stock_basic", "ALL", "success", f"{len(rows)} rows")
    return [r[0] for r in rows]


def _guess_market(code: str) -> str:
    """根据股票代码前缀粗略判断交易所，类似Java里写个简单的策略/枚举映射"""
    if code.startswith(("60", "68")):
        return "上交所"
    if code.startswith(("00", "30")):
        return "深交所"
    if code.startswith(("8", "4")):
        return "北交所"
    return "未知"


def fetch_industry_for_codes(codes, sleep_sec=0.3):
    """
    可选：逐个股票补充精确行业信息（stock_individual_info_em）。
    全市场5000+只股票逐个调用会比较慢（几十分钟），建议只对你关心的股票池跑。
    """
    with get_conn() as conn:
        for i, code in enumerate(codes, 1):
            try:
                info = ak.stock_individual_info_em(symbol=code)
                # info是两列的DataFrame：item / value
                d = dict(zip(info["item"], info["value"]))
                industry = d.get("行业")
                list_date = d.get("上市时间")
                conn.execute(
                    "UPDATE stock_basic SET industry=?, list_date=? WHERE code=?",
                    (industry, str(list_date) if list_date else None, code),
                )
                if i % 50 == 0:
                    print(f"行业信息补充进度 {i}/{len(codes)}")
                time.sleep(sleep_sec)  # 避免请求过快被限流，类似Java里的Thread.sleep限速
            except Exception as e:
                log_fetch("stock_industry", code, "failed", str(e))


if __name__ == "__main__":
    fetch_stock_basic()
