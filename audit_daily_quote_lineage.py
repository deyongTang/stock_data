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
        print(f'rows={row[0]} ohlcv_lineage={row[1] or 0} derived_lineage={row[2] or 0} amount_turnover_lineage={row[3] or 0} legacy_unknown={row[4] or 0}')
        for source,count in conn.execute('SELECT coalesce(ohlcv_source,\'legacy_unknown\'),count(*) FROM daily_quote q LEFT JOIN daily_quote_lineage l USING(code,trade_date)'+where+' GROUP BY 1 ORDER BY 1',params): print(f'{source}: {count}')
    finally: conn.close()
if __name__=='__main__': main()
