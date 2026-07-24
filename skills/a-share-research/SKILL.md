---
name: a-share-research
description: Analyze a China A-share company or compare/screen A-shares using this repository's local SQLite database together with current public information. Use when the user asks for a stock analysis, investment-research brief, catalyst/risk review, peer comparison, valuation discussion, earnings/event update, or watchlist decision involving an A-share code or company.
---

# A-share research

Produce an evidence-led **LLM research rating**, not personalized investment advice. Use the local database as the user's continuously maintained research library and public sources for current disclosures. State the as-of date for every important data category.

## Operating contract

- Treat this repository's database as evidence supplied to the LLM, not as the analyst or the final decision-maker.
- Keep scheduled jobs limited to fetching, validating, and repairing data. Never add LLM analysis, ratings, or paid model calls to a scheduled job.
- Perform analysis only when the user explicitly requests it. Then synthesize the local evidence and necessary public information into the LLM's own research rating.
- Present the **LLM research rating** first. Present the local `stock_rating` factor grade only as one dated input, never as the report's final rating or recommendation.

## Workflow

1. Resolve the company and stock code. If the request is a screen, define the universe, period, metrics, and constraints before querying.
2. Inspect local coverage before drawing conclusions. Query `stock_basic`, `daily_quote`, `financial_indicator`, `stock_rating`, `stock_news`, `stock_concept`, and the two capital-flow tables as relevant. Record latest trade date, latest report period, rating date, and missing fields.
3. Use the repository MCP tools when the `a-stock-db` server is connected; otherwise make read-only SQLite queries against `a_stock.db`. Read `schema.sql` before writing unfamiliar SQL. Never modify the database during analysis unless the user explicitly asks to refresh data or ratings.
4. For time-sensitive claims—price, market value, company announcements, earnings, policy, macro conditions, institutional actions, or news—search the web. Prefer primary sources: exchange disclosures, company filings/IR, CSRC and official statistics. Use reputable financial media only for context; cite the direct source links beside the claims.
5. Reconcile conflicts explicitly. Do not silently mix dates, reporting scopes, units, adjusted/unadjusted prices, or different definitions of capital flow. Treat stale local data as historical context, not current fact.
6. Separate facts from inference. Explain causal claims as hypotheses and give disconfirming evidence or what would change the view.

## Analysis standard

Use the relevant modules below; omit irrelevant ones rather than inventing coverage.

- **Business and industry:** revenue/profit drivers, industry position, concepts/industry labels, and relevant policy or demand conditions.
- **Financial quality:** growth, profitability, balance-sheet risk, cash-flow limitations, and report-period comparability. Flag null or stale fields instead of treating them as zero.
- **Valuation:** compare P/E, P/B, market cap, or other multiples only when the data definition and peer set are comparable. The repository's `close / eps` value factor is a cross-sectional signal, not a complete valuation.
- **Price and technical context:** 20-day momentum, trend, volume/turnover availability, recent volatility, and key price levels only if supported by price history. Do not promise target prices or certain returns.
- **Catalysts and risks:** distinguish dated, evidence-backed catalysts from generic possibilities; include downside triggers, liquidity/data-quality risks, and policy/industry risks.
- **LLM rating:** make an explicit, evidence-based research judgment (for example: 积极关注 / 关注 / 中性观察 / 谨慎 / 回避). Explain the key evidence, catalyst, risk, and falsifier. Do not translate it into a personalized trade, position-size, or certainty claim.
- **Quantitative input:** explain the local rule score as a relative, historical factor signal that supports or challenges the LLM's judgment. Do not let its `A/B/C/D/F` label determine the final LLM rating.

## Required output shape

Write in Chinese unless the user asks otherwise. Start with a one-paragraph conclusion that includes the research as-of date and confidence/data-quality qualifier. Then use concise sections:

1. 大模型研究评级与置信度（facts vs. inference clearly marked）
2. 大模型评级理由（business, financial, valuation, price, and risk evidence)
3. 支撑逻辑与估值/走势（only applicable evidence)
4. 催化剂、风险与反证条件
5. 需跟踪事项（next results, announcements, prices, or data refreshes)
6. 量化与数据附件（latest local factor grade, dates, missing fields, and sources)

For a stock screen, output the screening definition, query-date, ranked results, exclusions/missing data, and why the screen is not a recommendation.

## Guardrails

- Never claim access to real-time price, insider data, or a source that was not actually queried.
- Never fabricate numbers, citations, peer comparisons, or news. Cite public-web claims directly.
- Do not give individualized trading, position-sizing, or suitability advice. If asked, provide general educational risk framing instead.
- Treat `stock_news`, concept labels, and capital flow as context signals, not proof of fundamentals or causality.
- Before a decision-oriented conclusion, disclose gaps such as stale quotes, unavailable industry/market-cap data, incomplete financial fields, or a non-representative peer set.

## Local query reference

Read [references/local-data.md](references/local-data.md) before direct SQLite work or when evaluating data coverage. Read [references/research-prompt.md](references/research-prompt.md) when the user wants a copyable standalone prompt for another model.
