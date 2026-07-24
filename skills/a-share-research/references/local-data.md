# Local data reference

Use `a_stock.db` next to the repository scripts. It is generated locally and may be absent or stale. Use read-only queries during research.

## Coverage checks

```sql
SELECT
  (SELECT MAX(trade_date) FROM daily_quote) AS latest_quote_date,
  (SELECT MAX(report_date) FROM financial_indicator) AS latest_report_date,
  (SELECT MAX(rate_date) FROM stock_rating) AS latest_rating_date,
  (SELECT COUNT(*) FROM stock_basic) AS stock_count;
```

For one stock, use `stock_basic.code` plus its latest available rows from `daily_quote`, `financial_indicator`, and `stock_rating`. The MCP `get_stock_snapshot` tool provides this shape when connected.

## Important interpretation

- `daily_quote.amount` and `turnover` can be null when sourced from Tencent fallback; do not infer zero activity.
- `financial_indicator.revenue` and `net_profit` are frequently null. `gross_margin` can be null market-wide. Do not compute ratios from missing values.
- `stock_rating` is a historical cross-sectional factor score: value 30%, momentum 30%, quality 40%. It is neither a price target nor a recommendation.
- `stock_concept` and `capital_flow` have partial coverage only. `capital_flow_summary` has a different source/definition; do not label its `net_inflow` as main-force flow.
- `market_snapshot` stores Tencent quote-time PE(TTM), PB, total/float market cap and turnover for the focus pool. Use its `trade_date` and `quote_time`; it is not a historical valuation series outside the dates it was refreshed.
- `stock_basic.industry`, shares, and market-cap fields can be incomplete. Verify current market-cap and sector facts publicly when material.

## Safe query practice

Use `schema.sql` as the source of truth. Avoid joins that accidentally multiply rows across daily/news/concept records. Select a latest row per code in a CTE first, then join. Keep result sets narrow and date-bounded.
