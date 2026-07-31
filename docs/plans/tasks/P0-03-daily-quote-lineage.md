# P0-03：修复单日行情派生值并建立字段组血缘

> 状态：研发完成，待独立验收
> 优先级：P0 / G1 数据可信
> 设计与验收：总工程师
> 实施：研发工程师
> 依据：[ADR-0003](../../decisions/ADR-0003-daily-quote-lineage.md)
> 建议模型：GPT-5.6 Terra，`high`
> 预计工期：3–5 个工作日

## 一、任务目标

修复腾讯单日抓取无法计算涨跌额、涨跌幅和振幅的问题，并让 `daily_quote` 的 OHLCV、派生字段、成交额/换手率分别具有可查询的数据来源、复权口径和抓取时间。

本任务不扩展因子，不重算历史评级，不把现有未知来源数据伪装成可信数据。

## 二、生产快照证据

2026-07-31 只读盘点：

- `daily_quote` 共 403,921 行，只有 243 行具有成交额、222 行具有换手率；
- 2026-07-29 的 5,039 行中，5,032 行缺少 change/pct_change/amplitude；
- 2026-07-30 的 4,876 行中，4,869 行缺少上述字段；
- 2026-07-31 的 5,049 行中，5,044 行缺少上述字段；
- `daily_quote` 没有来源、复权或前收日期字段；
- `fetch_enrich.py` 当前可覆盖 OHLCV 和派生字段，无法证明最终字段来自历史行情还是实时快照。

这些数字是任务设计时的实测快照，不是验收常量。研发必须在副本上重新测量。

## 三、目标结构

新增迁移 `migrations/0002_add_daily_quote_lineage.sql`，只创建：

```text
daily_quote_lineage
├── code
├── trade_date
├── ohlcv_source
├── price_adjustment
├── ohlcv_fetched_at
├── derived_source
├── previous_trade_date
├── derived_status
├── derived_fetched_at
├── amount_turnover_source
├── amount_turnover_fetched_at
└── PRIMARY KEY(code, trade_date)
```

`schema.sql` 同步声明相同结构。迁移只含 DDL，不包含历史数据回填。外键引用 `daily_quote(code, trade_date)`；如 SQLite 对现有约束有兼容问题，研发必须停下说明，不得取消引用完整性。

## 四、实现要求

### 4.1 修复腾讯单日派生值

改造 `fetch_daily_tx.py`：

1. 对目标起始日向前扩展足够的日历窗口，以取得目标日前最近一条同源 `qfq` 收盘价；
2. 只写入调用者原始要求的 `[start_date, end_date]`；
3. change、pct_change、amplitude 使用同一腾讯响应中的前收计算；
4. 记录实际 `previous_trade_date`；
5. 找不到可靠前收时三个字段保持 NULL，`derived_status` 明确为缺少前收；
6. 不增加每只股票的请求次数，不降低现有限流间隔。

窗口长度不得凭感觉写死后不解释。测试至少覆盖周末、长假、停牌后复牌和首次可用记录；若固定窗口仍不能覆盖长停牌，应明确降级为 NULL，不得跨来源补值。

### 4.2 东方财富历史写入血缘

`fetch_daily.py` 保持原业务字段映射，新增对应血缘：

- OHLCV 来源为实际东方财富历史端点；
- 复权为 `qfq`；
- 原生涨跌字段记录为来源原生值；
- 成交额和换手率记录为同一来源。

不得修改端点、重试或限流策略。

### 4.3 限制实时快照写入边界

改造 `fetch_enrich.py`：

- 只对已存在的同日 `daily_quote` 补充 amount、turnover；
- 不再覆盖 open、high、low、close、volume、change、pct_change、amplitude；
- 不因实时快照单独创建 `daily_quote` 行；
- 更新 amount/turnover 时同步更新对应血缘；
- `market_snapshot`、股本和估值逻辑保持不变。

### 4.4 血缘写入必须与业务数据原子提交

同一抓取结果的 `daily_quote` 与 `daily_quote_lineage` 更新必须处于同一事务。失败时两者一起回滚。不同字段组的 upsert 不能把未参与本次抓取的血缘列覆盖为 NULL。

### 4.5 新增只读审计命令

新增薄 CLI `audit_daily_quote_lineage.py`：

- `--db` 必填且必须为已存在的绝对路径；
- 默认只读打开；
- 支持 `--start`、`--end`；
- 输出 OHLCV 血缘覆盖、派生字段覆盖、成交额/换手率覆盖、未知血缘数、按来源分组和异常组合；
- 不抓取、不修复、不写数据库。

## 五、兼容与边界

- `daily_quote` 现有列、唯一键和查询语义不变；
- MCP 工具名称、参数和返回结构不变；
- 评级仍只读取 canonical close，不因本任务改变评分公式；
- 已有无血缘行保持不变，查询时视为 `legacy_unknown`；
- P0-02 的 market calendar、覆盖率门槛和 verified 登记不变；
- 不执行历史评级、收益或权重重算。

## 六、禁止事项

- 不修改 `WEIGHTS`、`RATING_BANDS`、缺失值处理或因子公式；
- 不修改 P0-02/P0-02a 表结构或质量登记；
- 不修改生产 `a_stock.db`；
- 不将实时未复权 OHLC 写入 canonical 日线；
- 不根据字段值猜测历史来源；
- 不增加网络请求次数级别，不全市场调用 `fetch_enrich`；
- 不联网安装依赖，不启动定时任务，不 push；
- 不处理财务披露时间、模型版本或策略评估问题。

## 七、测试要求

全部测试离线并使用临时数据库和 mock DataFrame，至少覆盖：

1. `0002` 只含 DDL，迁移幂等且不回填历史数据；
2. 单日请求能用目标日前一条同源记录计算三个派生字段；
3. 周末/长假后仍选择真实前收日期；
4. 无前收时保持 NULL 并记录明确状态；
5. 请求扩展窗口的数据不会越界写入；
6. 腾讯历史写入只更新 OHLCV/派生字段组；
7. 东方财富写入正确记录三个字段组；
8. 实时快照不覆盖 OHLCV/派生字段、不新建日线；
9. 多来源依次更新后，各字段组血缘均保留；
10. 业务行与血缘写入任一失败时整笔回滚；
11. 审计 CLI 只读，缺失/相对路径明确失败；
12. 原有 22 项测试继续通过。

## 八、验收要求

在生产在线副本上执行：

```bash
python -m unittest discover -s tests -v
python migrations/runner.py --db <副本> --status
python migrations/runner.py --db <副本>
python migrations/runner.py --db <副本> --status
python audit_daily_quote_lineage.py --db <绝对副本路径> --start 2026-07-24 --end 2026-07-31
```

另用 mock 数据对三种写入顺序做确定性对比：

```text
腾讯历史 → 实时快照
东方财富历史 → 实时快照
实时快照 → 历史行情
```

三种顺序最终都必须满足：canonical OHLCV 来自最后一次明确的 `qfq` 历史抓取，amount/turnover 来自实际提供它们的来源，血缘完整且无静默覆盖。

生产验收前必须给出：

- `daily_quote` 及 P0-02/P0-02a 相关表的迁移前后逻辑哈希；
- 单日派生值样例的逐公式复算；
- lineage 覆盖率与 `legacy_unknown` 数量；
- 网络请求次数未增加的证明；
- 所有 CLI 和 MCP 兼容检查。

## 九、提交建议

1. `feat: add daily quote lineage schema`
2. `fix: derive single-day quote fields with prior context`
3. `fix: preserve canonical OHLCV during enrichment`
4. `feat: add read-only quote lineage audit`
5. `docs: define daily quote source boundaries`

每个提交必须保持离线测试可运行。完成后等待总工程师验收，不得执行生产迁移或启动 P0-04。
