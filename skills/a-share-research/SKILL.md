---
name: a-share-research
description: Produce Codex-first GPT-5.6 A-share research ratings from the repository's dated evidence and current public disclosures. Use whenever the user asks to rate, 评级, 股票评级, 分析评级, judge, rank, compare, screen, or make a watchlist decision about one or more China A-share companies; the LLM rating is primary and the local rule grade is only a non-final baseline.
---

# A-share research

Produce an evidence-led **LLM research rating**, not personalized investment advice. Use the local database as the user's continuously maintained research library and public sources for current disclosures. State the as-of date for every important data category.

## Mandatory Codex-first trigger

- Any unqualified request to rate a stock or stock set means a Codex-first LLM rating using the active GPT-5.6 model.
- The active Codex model is the rating agent. Do not substitute the local rule engine, a factor table, or a legacy LLM-comment endpoint for the LLM's judgment.
- Do not run `rate_stocks.py` or refresh the rule baseline unless the user explicitly asks for a rule/quant/factor rating.
- For a formal/system rating, use registered evidence packets, produce `llm-rating-v1`, validate it fail-closed, and import it into the immutable ledger. If any step cannot be completed, disclose the exact incomplete step before presenting the result.

## Rating cadence

- Refresh and audit evidence after every trading day without calling the rating model.
- Run the standard Codex/GPT-5.6-sol rating during the weekend after the final trading day, normally using Friday's completed evidence.
- Rerate between weekly runs only after a material earnings or announcement event, a repaired evidence gap, a sharp price move, or an entry, invalidation, or exit trigger.
- Create a new immutable run for every rerating. Never update or delete the earlier prediction.

## Operating contract

- Treat this repository's database as evidence supplied to the LLM, not as the analyst or the final decision-maker.
- Keep scheduled jobs limited to fetching, validating, and repairing data. Never add LLM analysis, ratings, or paid model calls to a scheduled job.
- Perform analysis only when the user explicitly requests it. Then synthesize the local evidence and necessary public information into the LLM's own research rating.
- Present the **LLM research rating** first. Present the local `stock_rating` factor grade only as one dated input, never as the report's final rating or recommendation.

## Workflow

1. Resolve the company codes and requested scope. Do not expand to the whole market unless the user explicitly asks.
2. State the P0-05 milestone and metric advanced: normally P0-05B and structured LLM-rating coverage.
3. Read or generate the strict as-of evidence packet. Inspect local coverage and record quote, financial, valuation, flow, news, rule-baseline dates, lineage, and missing fields.
4. Use the repository MCP tools when the `a-stock-db` server is connected; otherwise make read-only SQLite queries against `a_stock.db`. Read `schema.sql` before writing unfamiliar SQL.
5. For time-sensitive claims—price, market value, company announcements, earnings, policy, macro conditions, institutional actions, or news—search the web. Prefer primary sources and cite direct links and dates. If current public verification is unavailable, limit the claim and disclose it.
6. The active Codex/GPT-5.6 model independently produces the primary rating without letting the rule grade determine the conclusion.
7. Produce overall direction, 5/20/60-day forecasts, return ranges, confidence, thesis, bear case, catalysts, risks, entry condition, invalidation condition, exit condition, and evidence references.
8. Reconcile conflicting dates and sources explicitly. Separate facts from inference and state what evidence would falsify the rating.
9. Put the local `stock_rating` factor grade only in a final appendix labeled `规则基线（非最终评级）`.
10. For a formal/system run, validate the complete `llm-rating-v1` payload and import it into the immutable ledger before claiming completion.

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

1. Codex 大模型主评级、总体方向与置信度
2. 5/20/60 日方向、预期收益区间与各周期置信度
3. 多头逻辑、反方观点和事实/推断边界
4. 基本面、估值、走势和证据引用
5. 催化剂、风险、入场条件、失效条件和退出条件
6. 数据日期、缺失项、来源和后续跟踪事项
7. 规则基线（非最终评级）

For a stock screen, output the screening definition, query-date, ranked results, exclusions/missing data, and why the screen is not a recommendation.

## Guardrails

- Never claim access to real-time price, insider data, or a source that was not actually queried.
- Never fabricate numbers, citations, peer comparisons, or news. Cite public-web claims directly.
- Do not give individualized trading, position-sizing, or suitability advice. If asked, provide general educational risk framing instead.
- Treat `stock_news`, concept labels, and capital flow as context signals, not proof of fundamentals or causality.
- Before a decision-oriented conclusion, disclose gaps such as stale quotes, unavailable industry/market-cap data, incomplete financial fields, or a non-representative peer set.

## Local query reference

Read [references/local-data.md](references/local-data.md) before direct SQLite work or when evaluating data coverage. Read [references/research-prompt.md](references/research-prompt.md) when the user wants a copyable standalone prompt for another model.
