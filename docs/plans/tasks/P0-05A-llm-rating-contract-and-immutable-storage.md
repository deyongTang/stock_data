# P0-05A：LLM 评级协议、统一证据包与不可变存储

> 状态：待研发实施  
> 优先级：P0 / 当前唯一研发任务  
> 设计与验收：总工程师  
> 依据：[项目北极星](../llm-trading-north-star.md) / [ADR-0005](../../decisions/ADR-0005-llm-first-trading-feedback-loop.md)

## 1. 目标

建立 Claude Code 和 Codex 共用的 LLM 评级边界：

1. 按 `evidence_as_of` 从 SQLite 生成 25 只热门股统一证据包；
2. 定义两个模型独立使用的结构化 JSON 协议；
3. 不可变保存证据、模型/提示词版本、原始可见输出和交易判断；
4. 为 P0-05B 的第一份真实双模型报告提供稳定接口。

本任务不调用大模型，不生成交易结论，不建立模拟组合。

## 2. 开工前

必须完整阅读北极星、ADR-0005、`AGENTS.md`、`schema.sql`、`migrations/runner.py`、`src/astock/rating/engine.py`、`src/astock/financial/observations.py` 和 `export_research_packet.py`。

先检查 `git status` 和测试基线。现有变更属于用户，不得回退、覆盖或整理无关文件。

## 3. JSON 协议

新增 `contracts/llm_rating_v1.schema.json`，并在 Python 导入器中实现等价的 fail-closed 校验；优先标准库，不新增重依赖。

一个文件只表示一个代理的一次独立运行。顶层必须包含：

```text
schema_version=llm-rating-v1, run_key, agent_name(claude_code|codex),
provider, model_name, model_version, prompt_version, evidence_as_of,
generated_at, scope_codes[], analyses[]
```

每只股票必须包含：

```text
code, evidence_packet_sha256, overall_direction(long|watch|avoid),
thesis, bear_case, catalysts[], risks[], entry_condition,
invalidation_condition, exit_condition, max_position_pct,
forecasts[], evidence_references[]
```

`forecasts` 必须恰好包含 5/20/60 三个交易日周期，每项包含 `horizon_days`、`direction`、`expected_return_low_pct`、`expected_return_high_pct`、`confidence`。校验下限≤上限、仓位 0–100、置信度 0–1、代码集完全一致，禁止未知字段和重复代码。

不要要求或保存隐藏思维链，只保存可见结论与证据。

## 4. 时间截面证据包

新增 `src/astock/llm/` 和：

```bash
python3 build_llm_evidence_packets.py --db <db> --as-of YYYY-MM-DD --output <dir>
```

要求：

- 参数必填，默认严格读取 `config/hot_pool.json` 的 25 只及原顺序；
- 完全离线，不抓取、不调用 LLM、不运行规则评级；
- 输出 25 个单股 JSON 和 manifest，并幂等登记 `llm_evidence_packet`；
- 同库/截面/schema 必须生成相同 canonical JSON SHA-256，`created_at` 不参与哈希；
- 单股缺数据仍生成包并写入 `missing_data[]`；配置、库或表非法时整批关闭失败。

证据包至少包含：

- 基本信息与 `evidence_as_of`；
- 截面及之前最近 60 个本地交易日 OHLCV 与血缘；
- 最新合格 `financial_observation`：`date(disclosure_date) < evidence_as_of` 且 `date(first_observed_at) < evidence_as_of`；
- 截面及之前最新估值快照；
- 截面及之前最近 20 日资金流，两个来源保持原字段语义；
- 时间可解析且不晚于截面的最近 10 条新闻；
- 概念标签明示 `point_in_time=false`；
- 截面及之前最近规则评级明示 `role=baseline_not_final_rating`；
- 各类数据日期分开展示，每个可引用项都有稳定 `evidence_id`。

禁止直接用 `llm_rating.get_stock_context()` 充当新证据包，它不是严格历史截面。

## 5. 不可变存储

新增纯 DDL `migrations/0004_add_llm_prediction_ledger.sql`，同步 `schema.sql`，不回填。新增：

1. `llm_evidence_packet`：代码、截面、schema、canonical JSON/哈希、创建时间；
2. `llm_analysis_run`：`run_key`、代理/模型/提示词版本、截面、生成/导入时间、范围、原 payload/哈希；
3. `llm_stock_analysis`：关联 run/packet，保存个股方向、多空逻辑、催化剂、风险、入场/失效/退出、仓位上限、原始可见 JSON/哈希；`UNIQUE(run_id, code)`；
4. `llm_horizon_forecast`：三周期方向、收益区间和置信度；`PRIMARY KEY(analysis_id, horizon_days)`；
5. `llm_evidence_reference`：`analysis_id, reference_order, evidence_id, claim`。

补齐外键、`CHECK` 和查询索引。五张表在数据库层禁止 `UPDATE` / `DELETE`；更正只能新增 packet/run。不得破坏事务回滚。

## 6. 严格导入器

新增：

```bash
python3 import_llm_ratings.py --db <db> --input <llm-rating-v1.json>
```

- 只导入已存在且哈希匹配的 packet；每个 `evidence_id` 必须在该 packet 中；
- 默认要求 `scope_codes` 完全匹配当前 25 只；
- 先全量校验，再单事务写入；任一失败零写入；
- 同 `run_key`+同 payload 幂等，同 `run_key`+不同 payload 拒绝；修正必须新 `run_key`；
- 不产生共识结果，不读另一模型结果，不写 `stock_rating`；
- 输入必须是纯 JSON，不容忍 Markdown fence 或协议外文本。

## 7. 边界

允许修改：`schema.sql`、新 `0004`、新 contract、新 `src/astock/llm/`、两个薄 CLI、直接相关测试/fixture/文档和交付报告。

禁止：外网或付费 API；修改/迁移/写生产库；运行生产抓取/日任务/评级；修改股票池、调度、因子、权重、档位、`stock_rating` 或 `rating_performance`；开发裁决报告、模拟组合、收益评价或实盘；历史倒灌；迁移回填；测试碰生产库。

## 8. 必须测试

1. `0004` 纯 DDL，新库/在线副本迁移不改旧表行数与逻辑哈希；
2. 25 只配置严格校验；
3. 同截面生成和 packet 登记幂等；
4. 未来数据不入包，财务披露/首观察日等于截面时不可用；
5. 日期分日展示，缺失/陈旧明示，概念非 PIT，规则只是基线；
6. Schema 对未知字段、周期错误、越界值、无效方向、重复代码全部 fail-closed；
7. packet 哈希或证据引用错误时整批零写入；
8. 导入幂等，同 run 不同 payload 拒绝；
9. Claude Code/Codex 对同批 packet 独立导入且不覆盖；
10. 五张表 `UPDATE`/`DELETE` 被拒绝，失败事务可回滚，不留残行；
11. 旧功能与现有全量测试继续通过；
12. 全程无网络、无付费调用、无生产写入。

## 9. 验收与停止点

执行全量 unittest、compileall、`git diff --check`、临时/生产副本迁移、`integrity_check` 和 `foreign_key_check`。用离线 fixture 演示 packet/manifest、Claude Code/Codex 独立导入、三周期和证据引用查询、重复导入幂等。

写入 `docs/reviews/P0-05A-研发交付报告.md`，包含 GO/NO-GO、改动清单、协议/表结构、截面规则、测试总数、迁移前后对比、幂等/原子/不可变/双模型证据、限制与外网/付费/生产写入披露。

完成后立即停止：不应用 `0004` 到生产，不处理生产 25 只，不调用 Claude/Codex，不启动 P0-05B。
