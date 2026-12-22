# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A SQLite + akshare based A股 (China A-share) evidence pipeline and LLM trading-research system. It stores point-in-time market evidence, compares rule-based and LLM ratings, and is being extended to track immutable predictions, paper portfolios, and realized outcomes.

## Project North Star (authoritative)

The authoritative business goal and implementation order are defined in `docs/plans/llm-trading-north-star.md` and ADR-0005. The system's goal is to use Claude/Codex as independent primary stock-rating agents, turn ratings into risk-controlled paper portfolios, and optimize models/prompts/evidence/position rules from realized 1/5/20/60-day outcomes. The rule model is a baseline and evidence input, not the final product.

Current operating policy for this repository: Codex is the primary agent for rating work, and GPT-5.6 is the core model for the main rating path. Default any "rating" task to the Codex-first LLM workflow unless the user explicitly asks for a rule-baseline screen.

Mandatory rating trigger: when the user asks to "rate", "评级", "分析评级", "股票评级", or otherwise requests a final stock judgment, use `skills/a-share-research/SKILL.md`. Do not run `rate_stocks.py`, `refresh_ratings`, or present `stock_rating` as the answer unless the user explicitly asks for a rule/quant/factor baseline. A completed rating must be produced by the active Codex model and lead with the LLM conclusion; it must include evidence/data dates and gaps, overall direction, 5/20/60-day forecasts with confidence and return ranges, thesis, bear case, catalysts, risks, entry/invalidation/exit conditions, and evidence references. The rule grade belongs only in a clearly labeled baseline appendix. For a system/formal rating, generate and validate `llm-rating-v1` and import it into the immutable LLM ledger; if persistence cannot be completed, say so explicitly and do not claim the formal rating is complete.

Rating cadence is mandatory: trading-day jobs update, validate, and repair evidence only. After the final trading day of each week, run the standard Codex/GPT-5.6-sol rating during the weekend using the completed Friday evidence. Add an event-driven immutable rerating after material earnings, announcements, evidence repairs, sharp price moves, or an invalidation trigger. Never overwrite an earlier rating; every rerating gets a new run. See `docs/operations/codex-rating-operations.md`.

Every new task must state which P0-05/P0-06 milestone and trading metric it advances. Infrastructure, data expansion, report polish, or refactors that do not directly unblock LLM rating or outcome feedback are out of scope by default. Scheduled data jobs remain fetch/validate/repair only and never call paid models. No automatic live brokerage execution is allowed before paper-trading and risk gates pass.

**Important environment note:** akshare's East Money `push2`/`push2his` endpoints (used by `fetch_basic.py` and `fetch_daily.py`) get anti-scraping rate-limited under sustained/bursty use — TLS handshake succeeds but the connection resets before a response (`RemoteDisconnected`), regardless of client (curl and Python both affected identically, so it's not a TLS-fingerprint thing). It's not a general network outage: East Money's own web pages, Sina, and Tencent endpoints keep working fine throughout. When `fetch_daily.py`/`fetch_basic.py` start failing, don't fight it — use the fallbacks below instead of retrying the same endpoint:
- **`fetch_daily_tx.py`** — daily OHLC history from Tencent (`proxy.finance.qq.com`, via `ak.stock_zh_a_hist_tx`), a completely different backend from East Money's push2. Same CLI shape as `fetch_daily.py` (`--codes`, `--start`, `--end`). No turnover/real yuan-amount field (Tencent's "amount" column is actually lot-volume, not turnover), so `amount`/`turnover` are left NULL and `change`/`pct_change`/`amplitude` are computed locally from consecutive closes. Doesn't support BJ-exchange codes (skipped, logged). `daily_update.py` uses this by default now.
- `fetch_financial.py` already goes through Sina (`money.finance.sina.com.cn`), not East Money, so it's usually unaffected — but it silently returns 0 rows unless `start_year` exactly matches a year in that stock's report-period dropdown on Sina's page. `fetch_financial.py` now looks up each code's IPO year from `stock_basic.list_date` and passes that automatically; don't reintroduce a hardcoded default.
- Sina's gross-margin field (`销售毛利率(%)`) has been empty market-wide for a while (not a bug on our end) — `rating.py`'s quality factor degrades to ROE+debt-ratio average when `gross_margin` is entirely null market-wide, rather than propagating NaN into every score.
- `fetch_news.py` (see below) hits a third East Money surface (`stock_news_em`, search-index backed) that has stayed reliable even when push2 is rate-limited.
- **`fetch_enrich.py`** — endpoints adopted from the open-source [a-stock-data](https://github.com/simonlin1212/a-stock-data) SKILL.md (Apache 2.0), which documents the exact East Money risk-control thresholds we kept hitting (>5 req/s or ≥200 req/min → temp IP ban; plus intermittent connection-level blocking of residential IPs on push2/push2his that manifests as `RemoteDisconnected` and clears after minutes — not a code bug). Endpoints: ① Tencent `qt.gtimg.cn` batch quote (one request for many codes; real PE-TTM/PB/market-cap/turnover — no rate limit) → `market_snapshot` + fills `stock_basic` shares, ② East Money `fflow/daykline` 120-day per-stock capital flow → `capital_flow`, with an **automatic Sina fallback** (`sina_fund_flow_backup`) that writes day-level total/large-order net inflow to `capital_flow_summary` whenever East Money blocks — so a flow run rarely comes back empty, ③ East Money `slist` board membership → `stock_concept` + fills `stock_basic.industry` (heuristic: first board returned is the industry). East Money calls go through a serial throttle (`_em_throttle`, ≥1.2s + jitter); even so, a 25-code serial run of fflow can trip the intermittent block minutes after a single test call succeeded — retry later with a larger interval rather than immediately. Defaults to the 25-code `DEFAULT_POOL`; do **not** run market-wide. That repo's SKILL.md has ~40 more documented endpoints (龙虎榜, 融资融券, 北向资金, 研报, 公告, 涨停池…) worth consulting before writing any new fetcher.

**Runtime boundary (OPS-004):** Codex/Claude restricted sandboxes have no DNS — a network failure there (e.g. `NameResolutionError` for every Tencent request) says nothing about production data-source availability. Judge production sources only from the host machine. Production scheduled jobs run via host launchd; manual production smoke tests must also run on the host. Scheduled jobs remain fetch/validate/audit only — never rating, never paid models. `hot_pool_daily.py` now runs a one-request strict-timeout Tencent connectivity preflight (`src/astock/ops/preflight.py`) before the 25 per-stock requests, classifies failures as `environment_network_unavailable` / `source_unavailable` / `response_structure_error`, and aborts before the daily requests and before enrich. Project code stays direct-connect by default; proxies are honored only via standard `HTTP(S)_PROXY` env vars — never hardcode them.

## Commands

迁移只负责结构；历史数据回填必须使用独立、幂等的命令，不能写入迁移 SQL。定时数据任务只负责抓取、验证与刷新本地日历，不触发评级或付费模型。

```bash
pip install -r requirements.txt

# One-shot: init DB + fetch basic info + fetch last 90 days of daily quotes + fetch financials + rate
python main.py
python main.py --start 20190101 --end 20260709   # full history (slow: tens of minutes+)
python main.py --skip-financial                  # skip financial indicators (slow endpoint)

# Individual steps, useful for testing against a handful of codes first
python fetch_basic.py                                          # full-market code list (fast, one call)
python fetch_daily.py --codes 600519,000001,300750 --start 20240101      # East Money source; watch for rate-limiting
python fetch_daily_tx.py --codes 600519,000001,300750 --start 20240101   # Tencent fallback, use when the above gets rate-limited
python fetch_financial.py --codes 600519,000001,300750
python fetch_news.py --codes 600519,000001,300750               # per-stock news headlines for LLM qualitative context
python fetch_enrich.py --codes 600519,300700                    # market cap/PE/PB/turnover + capital flow + board/industry tags (defaults to the 25-stock hot pool; do NOT run market-wide, East Money will ban the IP)
python query_examples.py                                       # sample screening/backtest queries

# Daily incremental update: (re-)init DB schema (safe, idempotent) + fetch that day's quotes only
python daily_update.py                     # today
python daily_update.py --date 20260709     # backfill a specific trading day

# Focus pool: the maintained "watchlist" pipeline (codes in config/focus_pool.json).
# Smart-incremental daily backfill + financials + news + enrich (valuation/flow/boards) + a
# self-audit that logs remaining gaps to fetch_log. This is what the launchd job runs.
python focus_pool.py                       # full refresh of config/focus_pool.json codes
python focus_pool.py --financial-only      # only refresh financial indicators
python focus_pool.py --skip-flow --skip-boards   # skip the East Money-throttled steps
python focus_pool.py --codes 600519,300700 # ad-hoc codes, ignore focus_pool.json

# Reports / exports over the pool (read-only; no fetching)
python generate_hot_pool_report.py         # HTML idea-triage board over fetch_enrich.DEFAULT_POOL → reports/
python export_research_packet.py 600519    # Markdown evidence packet for one code (for the Public Equity Investing plugin)

# Rule-based rating only (seconds, whole market)
python rate_stocks.py
# Rule-based rating + LLM commentary for top N (requires ANTHROPIC_API_KEY, costs $ per call)
python rate_stocks.py --with-llm --top 20

# MCP server (exposes the DB as tools for Claude Desktop/Code)
pip install mcp
mcp dev mcp_server.py     # local interactive tool tester
```

Run `python3 -m unittest discover -s tests -v` for the test suite. There is no separate linter or build step.

## Architecture

Pipeline stages, each an independent script but chained together by `main.py`:

1. **`src/astock/db/connection.py`** — single source of DB access; root `db.py` is a temporary compatibility wrapper. In a source tree it resolves root `a_stock.db` and `schema.sql` without relying on the current directory. A wheel installation must set absolute `ASTOCK_PROJECT_ROOT`, or both `ASTOCK_DB_PATH` and `ASTOCK_SCHEMA_PATH`; it never guesses an installation-directory database. It sets `row_factory = sqlite3.Row`, commits/rolls back automatically, and sets `PRAGMA journal_mode=WAL`. `init_db()` runs `schema.sql` via `executescript`. Never nest `with get_conn()` blocks (opening a second connection while the first is uncommitted deadlocks on the file lock even under WAL) — call `log_fetch`/other helpers after the outer `with` exits, not inside it.
2. **`schema.sql`** — 10 tables: `stock_basic` (code/name/market/industry dictionary), `daily_quote` (OHLCV + turnover, `UNIQUE(code, trade_date)`), `financial_indicator` (EPS/ROE/debt ratio/gross margin by report period, `UNIQUE(code, report_date)`), `fetch_log` (per-task success/failure audit trail — also written by `focus_pool.py`'s self-audit under task names `focus_pool_audit`), `stock_rating` (one row per code per rating run date, `UNIQUE(code, rate_date)`), `stock_news` (per-stock news headlines, deduped on `UNIQUE(url)`), `stock_concept` (concept/theme board tags per stock with East Money's stated reasoning, `UNIQUE(code, concept_code)`), `capital_flow` (daily main/large/medium/small net fund inflow from East Money, `UNIQUE(code, trade_date)`), `capital_flow_summary` (Sina fallback for capital flow — day-level *total* net inflow + r0 large-order proxy, kept in a **separate** table with `UNIQUE(code, trade_date, source)` so a total-net figure is never mislabeled as main-force net; `fetch_capital_flow` auto-writes here when East Money `push2his` is blocked), `market_snapshot` (per-day valuation snapshot from Tencent batch quote — `pe_ttm`/`pb`/`total_market_cap`/`float_market_cap`/`turnover`, `UNIQUE(code, trade_date, source)`; kept out of the static `stock_basic` on purpose). All writes use `ON CONFLICT ... DO UPDATE`/`DO NOTHING` upsert semantics.
   `stock_concept`/`capital_flow`/`capital_flow_summary`/`market_snapshot` are populated for the **focus pool** (`config/focus_pool.json`) and the 25-code `DEFAULT_POOL` in `fetch_enrich.py`, not market-wide — extending to the whole market would trip East Money's IP ban (see the `fetch_enrich.py` note). These now come from `fetch_enrich.py`/`focus_pool.py` (Tencent + East Money + Sina fallback), **not** the old adata MCP path — the earlier "requires an interactive agent session per code" note is obsolete; run `python focus_pool.py` instead.
3. **`daily_update.py`** — thin daily-cron entry point: calls `db.init_db()` (idempotent, `CREATE TABLE IF NOT EXISTS`, safe to run repeatedly without touching existing data) then fetches a single date's quotes (default today, or `--date YYYYMMDD` to backfill) via `fetch_daily_tx.run` (Tencent source, not the rate-limit-prone East Money one — see the fallback note above). Does not touch `stock_basic` or trigger rating — those are separate, deliberately manual steps (`fetch_basic.py`, `rate_stocks.py`).
4. **`fetch_basic.py` / `fetch_daily.py` / `fetch_daily_tx.py` / `fetch_financial.py` / `fetch_news.py`** — one wrapper per external data source/table, each mapping Chinese-named DataFrame columns into the schema and upserting. All accept `--codes` (comma-separated) to scope a run, otherwise default to `get_all_codes()` (everything in `stock_basic`, imported from `fetch_daily.py`). Field names/endpoints can shift or get rate-limited between runs — if a KeyError or connection-reset appears, check `df.columns` / try the Tencent fallback before assuming the code is broken.
5. **`rating.py`** — the core scoring logic, pure pandas, no network/LLM calls. `load_factor_raw_data()` joins latest financials + latest/20-trading-day-ago close prices per code. `compute_ratings()` builds three cross-sectional percentile-rank factors (`_percentile_score`, 0-100 per factor, computed relative to the whole market on that date, not absolute value):
   - value: approximate PE (`close / eps`, loss-making stocks forced to PE=9999 so they rank worst)
   - momentum: 20-trading-day return
   - quality: average of ROE / gross margin / debt ratio percentiles (debt ratio inverted — lower is better); falls back to a ROE+debt-ratio-only average if `gross_margin` is null across the entire market snapshot (see Sina note above) instead of letting one all-null column NaN out every score
   Weighted sum (`WEIGHTS = {value: 0.3, momentum: 0.3, quality: 0.4}`) maps to letter grade via `RATING_BANDS` (A≥80, B≥60, C≥40, D≥20, else F).
6. **`rate_stocks.py`** — orchestrates `rating.py` + persists into `stock_rating` (`save_ratings`), optionally calls `llm_rating.generate_comment_for_code` per row (`--with-llm`, optionally capped with `--top N`) to backfill the `llm_comment` column. Rule scoring runs market-wide cheaply; LLM commentary is per-call cost/latency so it's meant to run only on top-ranked subsets.
7. **`llm_rating.py`** — deliberately split into a data-assembly layer (`get_stock_context`, `build_prompt` — no SDK dependency, testable standalone) and a model-call layer (`_call_llm`, the only function touching the `anthropic` SDK/`ANTHROPIC_API_KEY`). Swapping LLM providers means changing only `_call_llm`. `get_stock_context` pulls the 10 most recent `stock_news` titles and `stock_concept` tags alongside quotes/financials/rating — news titles only (not full article bodies) to keep prompt tokens down; the system prompt tells the model to prefer citing a concrete news event over restating raw numbers when one's available.
8. **`mcp_server.py`** — FastMCP server exposing the DB to LLM clients as tools: fixed-shape tools (`get_stock_snapshot`, `screen_stocks`, `get_price_history`, `get_stock_news`, `get_stock_concepts`, `refresh_ratings`) plus a text-to-SQL escape hatch (`get_schema` returns raw `schema.sql`, `run_sql` executes an arbitrary read-only query). `run_sql` is guarded by regex allow/deny lists (`_READONLY_PATTERN` must match `SELECT`/`WITH` prefix, `_FORBIDDEN_PATTERN` rejects `INSERT/UPDATE/DELETE/DROP/ALTER/CREATE/ATTACH/PRAGMA`) and caps results at 500 rows — this is the only safety layer between an LLM client and the database, so preserve it when touching this file. Configured for Claude Desktop via `claude_desktop_config.json` pointing at this script's absolute path.
9. **`query_examples.py`** — reference implementations of common screens (`screen_by_fundamentals`, `screen_by_momentum`) and a toy MA-crossover backtest (`simple_ma_backtest`, no fees/slippage — illustrative only).
10. **`focus_pool.py`** — the maintained watchlist driver over `config/focus_pool.json` (`{"codes": [...]}`, 6-digit strings). Orchestrates daily quotes (`fetch_daily_tx`) + financials + news + `fetch_enrich` (valuation/flow/boards), then **self-audits**. Two things to know: (a) `daily_start()` computes a *smart* incremental start date — it treats "any date where ≥100 codes have a quote" as the local trading calendar so weekends/holidays aren't flagged as gaps, then backfills any date where a pool code is missing or has a null OHLC field; (b) `audit_pool()` re-checks after fetching and logs anything still missing (quote gaps, blank financial fields, stale valuation snapshot vs latest quote, zero news) to `fetch_log` under `focus_pool_audit`. Design rule (from the skill, below): **scheduled/audit runs only fetch, validate, and repair data — never LLM calls, ratings, or paid model calls.**
11. **`generate_hot_pool_report.py` / `export_research_packet.py`** — read-only presentation over the pool. The former renders an HTML "idea-triage" board (grades are quantitative screen output, explicitly *not* buy/sell calls) to `reports/`; the latter emits a compact Markdown evidence packet for one code, meant to be pasted into the external Public Equity Investing plugin (which can't reach the local DB).

### Scheduling & agent config

- **`deploy/launchd/com.stockdata.focus-pool.plist`** — macOS LaunchAgent running `focus_pool.py` weekdays at 18:15 (after market close), logging to `logs/focus_pool.launchd.{out,err}.log`. Install with `launchctl load` (path is hardcoded to this repo's absolute location). It only refreshes data — no rating/LLM step, by design.
- **`deploy/launchd/com.stockdata.hot-pool-daily.plist`** — macOS LaunchAgent running `hot_pool_daily.py` weekdays at 22:15 for the 25-stock hot pool, with separate logs and lock. It fetches, enriches, and audits data only, and **hard-never rates**: `hot_pool_daily.py` runs no rule rating unless the manual host command passes `--allow-rule-rating` (default off), which the launchd wrapper never passes. Coverage gates additionally prevent an incomplete pool update from being mistaken for a complete-market rating input.
- **`skills/a-share-research/`** — a Skill (`SKILL.md` + `references/`) defining how an agent should *analyze* an A-share on demand: use the local DB as dated evidence, cross-check time-sensitive facts against public/web sources, and present the **LLM's own research rating first** — the local `stock_rating` letter grade is just one dated input, never the final call. Read this before doing analysis work in a session.
- **`AGENTS.md`** — a near-verbatim copy of this file targeted at Codex (s/Claude/Codex/). If you change architecture-level facts here, mirror them there so the two don't drift.

### Data flow

`fetch_basic.py` → populates `stock_basic` (must run first; other fetchers/queries depend on it for the code list) → `fetch_daily.py`/`fetch_daily_tx.py` + `fetch_financial.py` + `fetch_news.py` → `rating.py`/`rate_stocks.py` (reads daily_quote + financial_indicator, writes stock_rating) → `llm_rating.py` (reads all tables for one code, including news) → `mcp_server.py` (read layer over everything, plus a `refresh_ratings` tool that re-triggers step 3 without re-fetching).

### Known gaps for LLM analysis quality

`stock_basic.industry`, `total_share`, `float_share` are unpopulated market-wide — every akshare/adata source tried (`stock_zh_a_spot_em`, `stock_individual_info_em`) hits the same rate-limited East Money push2 surface, so market cap and sector-comparison context aren't available for the full market; `fetch_enrich.py` does fill `stock_basic.industry` (and `market_snapshot` cap/valuation) for the focus/hot pool via Tencent + East Money board membership, so pool codes have this even though the market doesn't. Retry those market-wide sources periodically rather than assuming they're permanently blocked. `financial_indicator.revenue`/`net_profit` are frequently null because the Sina field-name candidates in `fetch_financial.py`'s mapping don't match current page structure; worth re-checking `df.columns` before trusting those two columns. `stock_concept`/`capital_flow`/`capital_flow_summary`/`market_snapshot` are populated for `config/focus_pool.json` + `fetch_enrich.DEFAULT_POOL` only, on purpose (market-wide enrichment would trip the IP ban) — widen the pool by editing those, not by running enrich over `get_all_codes()`.
