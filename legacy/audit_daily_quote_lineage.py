#!/usr/bin/env python3
"""Read-only daily quote lineage coverage audit."""
import argparse
import sqlite3
from pathlib import Path

def main(argv=None):
    p=argparse.ArgumentParser()
    p.add_argument('--db', required=True, type=Path); p.add_argument('--start'); p.add_argument('--end')
    a=p.parse_args(argv)
    if not a.db.is_absolute() or not a.db.is_file(): p.error('--db 必须是已存在的绝对路径')
    conn=sqlite3.connect(f'file:{a.db}?mode=ro', uri=True)
    try:
        where=' WHERE (? IS NULL OR q.trade_date>=?) AND (? IS NULL OR q.trade_date<=?)'
        params=(a.start,a.start,a.end,a.end)
        row=conn.execute('''SELECT count(*), sum(l.ohlcv_source is not null), sum(l.derived_source is not null), sum(l.amount_turnover_source is not null), sum(l.code is null) FROM daily_quote q LEFT JOIN daily_quote_lineage l USING(code,trade_date)'''+where,params).fetchone()
        total=row[0]
        print(f'rows={total} ohlcv=registered:{row[1] or 0},unknown:{total-(row[1] or 0)} derived=registered:{row[2] or 0},unknown:{total-(row[2] or 0)} amount_turnover=registered:{row[3] or 0},unknown:{total-(row[3] or 0)} legacy_unknown={row[4] or 0}')
        for group, column in (("ohlcv", "ohlcv_source"), ("derived", "derived_source"), ("amount_turnover", "amount_turnover_source")):
            print(group + " sources:")
            for source,count in conn.execute(f'SELECT coalesce(l.{column},\'legacy_unknown\'),count(*) FROM daily_quote q LEFT JOIN daily_quote_lineage l USING(code,trade_date)'+where+f' GROUP BY l.{column} ORDER BY 1',params): print(f'  {source}: {count}')
        anomalies=conn.execute('''SELECT
          sum(l.ohlcv_source is not null AND (l.price_adjustment != 'qfq' OR l.ohlcv_fetched_at is null)),
          sum(l.derived_status='derived_from_prior_close' AND (l.previous_trade_date is null OR l.derived_source is null OR l.derived_fetched_at is null)),
          sum(l.derived_status='missing_prior_close' AND (l.previous_trade_date is not null OR q.change is not null OR q.pct_change is not null OR q.amplitude is not null)),
          sum(l.amount_turnover_source is not null AND (q.amount is null OR q.turnover is null OR l.amount_turnover_fetched_at is null))
          FROM daily_quote q LEFT JOIN daily_quote_lineage l USING(code,trade_date)'''+where,params).fetchone()
        print('anomalies ohlcv='+str(anomalies[0] or 0)+' derived_prior='+str(anomalies[1] or 0)+' derived_missing='+str(anomalies[2] or 0)+' amount_turnover='+str(anomalies[3] or 0))
    finally: conn.close()
if __name__=='__main__': main()
