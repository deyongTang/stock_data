# P0-04：建立财务披露时间截面与不可变观察

> 状态：生产发布完成，待下一完整交易日首次评级运营验收（2026-08-02）
> 优先级：P0 / G1 数据可信的最后一项
> 设计与验收：总工程师
> 实施：研发工程师
> 依据：[ADR-0004](../../decisions/ADR-0004-financial-point-in-time.md)
> 建议模型：GPT-5.6 Terra，`high`
> 预计工期：6–6.5 个工作日（研发评审后校准）

## 一、开工门槛

P0-03 的生产迁移 `0002` 已于 2026-08-01 获得明确批准并通过生产验收。研发可以正式开工 P0-04，但本任务仍禁止执行 P0-04 的生产迁移、回填、抓取或评级。

研发实现和副本验收结果见 [P0-04 研发交付与生产副本验收](../../reviews/P0-04-研发交付与副本验收.md)。生产库仍为 `0003 pending`；本任务单的生产禁止项继续有效，直到获得单独明确批准。

开工前必须确认：

```bash
python migrations/runner.py --db a_stock.db --status
# 0001 applied
# 0002 applied
```

## 二、任务目标

让评级引擎在任意 `as_of_date` 只能使用当时已经披露、且系统当时已经观察到的财务数值，并把每条评级实际使用的财务观察保存下来供审计。

完成后必须能够回答：

1. 某评级日每只股票使用了哪个报告期；
2. 报告何时披露，日期来自哪里，是实际值还是估算值；
3. 这组财务数值何时第一次被本地系统观察到；
4. 后续重述是否改变了数值，以及旧评级是否仍指向原版本；
5. 哪些股票因没有合格财务观察而使用了既有缺失值处理。

本任务不优化权重、不增加因子、不重算历史评级。

## 三、目标结构

新增纯 DDL 迁移 `migrations/0003_add_financial_point_in_time.sql`，并在 `schema.sql` 同步声明以下三张表。迁移中不得包含任何数据回填。

### 3.1 `financial_disclosure`

```text
code                    TEXT NOT NULL
report_date             TEXT NOT NULL
disclosure_date         TEXT
date_quality            TEXT NOT NULL
date_source             TEXT NOT NULL
source_detail           TEXT
observed_at             TEXT NOT NULL
PRIMARY KEY(code, report_date)
FOREIGN KEY(code) -> stock_basic(code)
```

`date_quality` 只允许：`actual`、`estimated_deadline`、`unresolved`。实际日期更新估算日期时允许覆盖当前披露元数据，但不得改写已经生成的 `financial_observation`。

### 3.2 `financial_observation`

```text
observation_id          INTEGER PRIMARY KEY
code                    TEXT NOT NULL
report_date             TEXT NOT NULL
revenue                 REAL
net_profit              REAL
eps                     REAL
roe                     REAL
debt_ratio              REAL
gross_margin            REAL
disclosure_date         TEXT NOT NULL
date_quality            TEXT NOT NULL
date_source             TEXT NOT NULL
data_source             TEXT NOT NULL
value_hash              TEXT NOT NULL
first_observed_at       TEXT NOT NULL
last_observed_at        TEXT NOT NULL
UNIQUE(code, report_date, disclosure_date, date_quality, data_source, value_hash)
FOREIGN KEY(code) -> stock_basic(code)
```

值哈希使用固定字段顺序和规范化 NULL 表达，算法固定为 SHA-256。相同版本重复抓取只更新 `last_observed_at`；值或披露证据变化必须追加版本。

### 3.3 `rating_financial_input`

```text
run_id                  INTEGER NOT NULL
code                    TEXT NOT NULL
observation_id          INTEGER
selection_status        TEXT NOT NULL
PRIMARY KEY(run_id, code)
FOREIGN KEY(run_id) -> rating_run(run_id)
FOREIGN KEY(observation_id) -> financial_observation(observation_id)
```

`selection_status` 只允许：`selected_actual`、`selected_estimated`、`no_eligible_observation`。没有合格观察时 `observation_id` 必须为 NULL，其余状态必须非 NULL；用 `CHECK` 约束表达。

## 四、实现要求

### 4.1 披露日采集

新增独立的披露日采集模块和薄 CLI。初版主源固定为 AKShare 官方文档中的巨潮批量接口：

- `stock_report_disclosure(market="沪深京", period)`：一次返回近四期沪深京预约及实际披露时间，作为 P0-04 生产主源；
- `stock_yysj_em(symbol, date)`：AkShare 1.18.44 在当前东财 29 列响应下存在列数错配，P0-04 不接入生产，仅保留失败证据和未来修复候选。

要求：

1. 按报告期一次批量请求沪深京，禁止对每只股票单独请求；
2. 只把“实际披露时间/实际披露”记为 `actual`，预约和变更日期只能保留在 `source_detail`，不能参与时间门槛；
3. 实际日为空时按 ADR-0004 的四个法定截止日生成 `estimated_deadline`；
4. 非标准报告期写 `unresolved` 并记录日志，不猜日期；
5. 请求串行节流；失败保留已有记录，不清空；
6. `--codes` 只控制落库范围，不得把批量接口退化为逐股票网络请求；
7. CLI 默认不得隐式跑全历史，必须显式传 `--periods`；巨潮只提供近四期，P0-04 不自行解析东财全历史响应；
8. 披露元数据允许先于 `financial_indicator` 落库；没有指标行时只保存 disclosure，不生成 observation，也不算失败。

### 4.2 财务抓取写入不可变观察

改造 `fetch_financial.py`：

1. `financial_indicator` 的现有最新值兼容写入保持不变；
2. 同一事务内读取对应披露元数据并写入 `financial_observation`；
3. 披露元数据缺失时，仅对四个标准报告期创建保守估算；非标准期不创建可用观察。生产盘点中 277,621 行仅 18 行非标准期，涉及 16 只股票，且 5,528 只股票的最新报告期全部为标准期，因此初版不增加非标准期回退规则；
4. 相同内容重复抓取幂等，数值变化追加新观察；
5. `financial_indicator` 与 observation 任一路径失败时整笔回滚；
6. 不把抓取时刻倒填成历史观察时刻。

建议把哈希、估算日期和 observation upsert 放入 `src/astock/financial/`，根脚本只保留 CLI 与兼容入口。

### 4.3 独立、幂等的存量登记命令

新增 `backfill_financial_observations.py`：

- `--db` 必填且必须为已存在的绝对路径；
- 默认 `--dry-run`，写入必须显式 `--apply`；
- 从现有 `financial_indicator` 生成披露估算和初始观察；
- `first_observed_at` 必须是命令真实执行时刻，不能伪造成报告历史披露时刻；
- 连跑两次内容不重复；
- 不修改 `financial_indicator`、评级或收益表；
- 迁移和回填严格分离。

### 4.4 评级引擎按时间截面选择

修改 `src/astock/rating/engine.py` 的财务输入查询：

```text
as_of_date > max(disclosure_date, date(first_observed_at))
```

在满足条件的观察中：

1. 每只股票先选最大的 `report_date`；
2. 同报告期再选 `first_observed_at` 不晚于截面的最新版本；
3. 不得退回读取无时间元数据的 `financial_indicator`；
4. 没有观察时保留现有 EPS/ROE/负债率/毛利率缺失处理，并记录 `no_eligible_observation`；
5. `WEIGHTS`、`RATING_BANDS`、PE 亏损处理、分位数方向和质量降级逻辑逐字不变。

`compute_ratings()` 必须在 DataFrame attrs 中返回每个参与评级代码的 observation 选择结果，供保存层使用。

### 4.5 保存评级输入并显式报告质量

修改 `save_ratings()`，让 `stock_rating`、`rating_run`、`rating_exclusion` 和 `rating_financial_input` 在同一事务内保存。任一失败整批回滚。

修改策略状态报告，使其在任何收益结论前输出：

- 价格截面质量；
- 已选实际披露观察数；
- 已选估算披露观察数；
- 无合格财务观察数；
- 没有 `rating_financial_input` 的旧跑批数。

旧的 `rating_run.data_quality='verified'` 只能表述为“价格截面已验证”，不得再暗示财务时间截面也已验证。

## 五、允许修改范围

- `schema.sql`
- `migrations/0003_add_financial_point_in_time.sql`
- `fetch_financial.py`
- 新增披露日采集和存量登记薄 CLI
- `src/astock/financial/` 新包
- `src/astock/rating/engine.py`
- `src/astock/rating/persistence.py`
- `src/astock/evaluation/` 中与质量披露直接相关的代码
- 对应测试和必要文档

如必须修改其他文件，先提交理由和影响清单，未经批准不得扩大范围。

## 六、禁止事项

- 不执行 P0-03 或 P0-04 的生产迁移、回填、抓取或评级；
- 不修改 `stock_rating` 结构，模型多版本留给 P0-05；
- 不重算或删除历史评级、历史收益；
- 不修改因子定义、权重、档位和缺失值公式；
- 不加入新因子、行业中性化、自动调权或机器学习训练；
- 不把预约日、抓取日或法定截止日标为 `actual`；
- 不允许历史评级使用晚于评级日才首次观察到的值；
- 不在迁移 SQL 中回填数据；
- 不全市场逐股票调用披露接口；
- 测试不得访问外网或生产数据库。

## 七、测试要求

全部自动测试使用临时数据库和 mock 数据，至少覆盖：

1. `0003` 只含 DDL，按顺序应用、幂等且不回填；
2. 四类标准报告期估算日正确，非标准期为 unresolved；
3. 实际披露日替代估算日，预约日期不会被当作 actual；披露先于指标到达时可以独立保存；
4. 巨潮接口每个报告期只调用一次，不按市场或股票放大请求数；东财列错配失败不会触发自动重试风暴；
5. 相同财务值重复抓取不新增 observation；
6. 财务值或披露证据变化会追加 observation，旧版本保留；
7. 财务兼容表与 observation 任一失败时原子回滚；
8. `as_of_date` 等于披露日或首次观察日时不可用，下一交易日可用；
9. 同报告期重述值不会泄漏到首次观察之前；
10. 多报告期选择当时可用的最大报告期，而非全表最大报告期；
11. 无合格观察时不回退旧表，并明确记录缺失状态；
12. 保存层原子写入 `rating_financial_input`；
13. 旧跑批缺少财务输入记录时，报告显式显示为未登记；
14. 对同一份已筛选输入，新旧评分公式输出逐值完全一致；
15. 原有 36 项测试继续通过。

## 八、提交建议

1. `docs: define financial point-in-time boundary`
2. `feat: add financial observation schema`
3. `feat: collect financial disclosure dates`
4. `feat: persist immutable financial observations`
5. `fix: select financial inputs as of rating date`
6. `feat: audit rating financial inputs`

每个提交都必须保持离线测试可运行。

## 九、验收命令

研发必须在生产在线副本上给出真实结果，禁止指向生产库：

```bash
python3 -m unittest discover -s tests -v
python migrations/runner.py --db <副本> --status
python migrations/runner.py --db <副本>
python migrations/runner.py --db <副本> --status

python backfill_financial_observations.py --db <绝对副本路径>
python backfill_financial_observations.py --db <绝对副本路径> --apply
python backfill_financial_observations.py --db <绝对副本路径> --apply

sqlite3 <副本> "PRAGMA foreign_key_check; PRAGMA integrity_check;"
```

另准备固定样本验证以下三个截面：披露日前、披露日当天、披露后的首个完整交易日。输出每只样本股票选中的 `report_date`、`disclosure_date`、`first_observed_at`、`observation_id` 和 `selection_status`。

受控联网冒烟已于 2026-08-01 完成：东财 11 页网络请求可达但 AkShare 因 29/22 列错配失败；巨潮 2026 一季、2025 年报、2025 三季分别返回 5,504、5,488、5,421 只股票，耗时约 0.61、1.26、2.29 秒，实际披露日分别覆盖 5,502、5,486、5,421 只。研发验收使用 mock，不再重复扩大真实请求；如需再做联网验证必须单独说明原因且不写生产库。

## 十、总工程师验收标准

1. 迁移只新增三张表，生产副本关键业务表行数和逻辑哈希不变；
2. 每条新评级可追溯到具体 observation 或明确的缺失状态；
3. 披露日与首次观察日双门槛无前视泄漏；
4. 重述版本追加而非覆盖，旧评级引用不改变；
5. 实际日、估算日、未解析三类证据不会混淆；
6. 存量登记真实记录首次观察时间，不能制造历史可用性；
7. 评级公式、权重、档位和价格截面对齐行为未改变；
8. 报告先披露价格与财务证据质量，再输出评级或收益；
9. 全部测试通过且不访问外网、不读写生产库；
10. 无范围外修改。

任一关键项不满足，P0-04 退回返工。P0-04 通过后复核 G1；G1 通过后才允许启动 P0-05，历史评级重建仍需独立任务批准。
