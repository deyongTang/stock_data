# P0-02：评级日期对齐与行情覆盖率门槛

> 状态：待研发执行
> 优先级：P0 / REF-001 通过后的首项正确性修复
> 设计与验收：总工程师
> 实施：研发工程师
> 依据：[ADR-0002 评级日采用严格时间截面对齐](../../decisions/ADR-0002-point-in-time-rating-date.md)
> 建议模型：GPT-5.6 Terra，`high`
> 预计工期：3–5 个工作日

## 一、任务目标

让每一条评级都能证明"它使用的价格来自评级当天"。本任务修复三个已确认缺陷：过期价格伪装成当日价格、动量窗口长度不可比、抓取失败时仍然产出全市场评级。

这是**正确性修复**，迁移前后评级结果**必然不同**。差异必须可解释、可复核，不得夹带任何权重、档位或因子公式的改动。

## 二、前置条件

- REF-001 已通过总工程师验收（2026-07-25）。
- Git 工作区干净，起点包含提交 `026d3d7`。
- 开工前阅读：`AGENTS.md`、[项目总体计划](../project-plan.md)、[ADR-0002](../../decisions/ADR-0002-point-in-time-rating-date.md)、本任务书。
- 开工前在 `var/backups/` 生成一份新的生产库备份，并记录 SHA-256；`a_stock_pre_refactor_20260724.db` 是 REF-001 的固定基线，**不得覆盖或删除**。

### 本任务单中数字的效力（2026-07-25 追加）

本任务单已因数字错误导致三次阻塞返工，因此明确区分两类数字：

| 类型 | 含义 | 出现位置 |
|---|---|---|
| **实测事实** | 总工程师在生产库上查证、且不随实现变化的历史数据 | 第三节缺陷事实表、4.7 历史分类表 |
| **参考量级** | 随 `as_of_date`、基准日口径或实现细节变化的派生值 | 4.8 验证三的对照数字 |

**参考量级一律不是验收目标值。** 实现口径调整后它们会立刻过期。研发实测后填入交接报告，由总工程师复核，不要反过来把实现凑到任务单的数字上。

若发现某个"实测事实"与你在副本上的复核结果不符，停下来报告——那说明总工程师查错了或数据变了，必须先查清。

## 三、缺陷事实

以下数字由总工程师在生产库上复核，任务单据此设计，研发无需重新论证：

| 评级日 | 评级数 | 当日真实有行情数 | 真实覆盖率 |
|---|---:|---:|---:|
| 2026-07-09 | 5203 | 5194 | 99.8% |
| 2026-07-14 | 5204 | 5197 | 99.9% |
| 2026-07-20 | 5204 | 5197 | 99.9% |
| 2026-07-21 | 5204 | 4983 | 95.8% |
| 2026-07-22 | 5204 | 59 | 1.1% |
| 2026-07-23 | 5205 | 3141 | 60.3% |

复核 SQL：

```sql
SELECT r.rate_date, COUNT(*) AS rated,
       SUM(CASE WHEN q.code IS NOT NULL THEN 1 ELSE 0 END) AS with_quote
FROM stock_rating r
LEFT JOIN daily_quote q ON q.code = r.code AND q.trade_date = r.rate_date
GROUP BY r.rate_date ORDER BY r.rate_date;
```

行情表本身存在缺口：2026-07-16 有 2284 条、07-17 有 2826 条、07-22 有 59 条，而完整交易日约 5200 条。

## 四、目标范围

### 4.1 新增 `market_calendar` 表

由 `daily_quote` 派生，可重复重算，不引入外部数据源。

```sql
CREATE TABLE IF NOT EXISTS market_calendar (
    trade_date     TEXT PRIMARY KEY,   -- YYYY-MM-DD
    quote_count    INTEGER NOT NULL,   -- 该日 daily_quote 实际条数
    universe_size  INTEGER NOT NULL,   -- 近似应交易股票数（见下）
    coverage_ratio REAL    NOT NULL,   -- quote_count / universe_size
    is_complete    INTEGER NOT NULL,   -- coverage_ratio >= 门槛 则为 1
    source         TEXT    NOT NULL DEFAULT 'derived_from_daily_quote',
    computed_at    TEXT    DEFAULT (datetime('now', 'localtime'))
);
```

`universe_size` 定义为：在 `[trade_date - 30 天, trade_date]` 自然日窗口内，`daily_quote` 中至少出现过一条记录的不同股票数。只使用历史窗口，不得引入 `trade_date` 之后的信息。

本表记录的是**本地数据完整度**，不是权威交易日历。禁止在注释、文档或变量名中把它称作"交易日历"而不加限定。

### 4.2 新增 `rating_run` 表

一次评级跑批一行，用于自证和复核。历史评级日也在这里补录（见 4.7），因此本表同时是**评级日质量登记表**。

```sql
CREATE TABLE IF NOT EXISTS rating_run (
    run_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    as_of_date          TEXT NOT NULL,
    model_version       TEXT NOT NULL DEFAULT 'rule3f-v1',
    data_quality        TEXT NOT NULL,   -- verified / legacy_unverified / invalid_stale_price
    momentum_base_date  TEXT,            -- 历史补录行留空
    universe_size       INTEGER,
    quote_count         INTEGER,
    coverage_ratio      REAL,
    gate_threshold      REAL,
    rated_count         INTEGER NOT NULL,
    excluded_count      INTEGER,
    code_version        TEXT,            -- git commit，取不到则写 unknown
    config_json         TEXT,            -- 权重与评级档位快照
    created_at          TEXT DEFAULT (datetime('now', 'localtime')),
    UNIQUE(as_of_date, model_version)
);
```

除 `as_of_date`、`model_version`、`data_quality`、`rated_count` 外其余列可空，是为了容纳 4.7 的历史补录行——那些字段对历史跑批已无法追溯。**新跑批必须写满全部字段**，由测试断言保证，不用 `CHECK` 约束。

`model_version` 本次固定为 `rule3f-v1`，只是为 P0-05 预留字段以避免二次迁移。**本任务不实现任何多版本并存逻辑。**

同一 `as_of_date` 重跑时按 `UNIQUE(as_of_date, model_version)` 覆盖更新——同一天同一版本本就应当只有一个结果。

### 4.3 新增 `rating_exclusion` 表

```sql
CREATE TABLE IF NOT EXISTS rating_exclusion (
    run_id  INTEGER NOT NULL,
    code    TEXT    NOT NULL,
    reason  TEXT    NOT NULL,   -- no_quote_on_as_of / no_momentum_base_quote
    PRIMARY KEY (run_id, code)
);
```

排除原因本次只有两类，均与价格相关。财务数据缺失**不作为排除原因**，其时间截面问题属 P0-04。

### 4.4 `stock_rating` 结构保持不变

**本任务不给 `stock_rating` 增加任何列，不改它的唯一键，不重建它。**

原设计曾计划增加 `run_id` / `price_date` / `data_quality` 三列，经复核全部不必要：

- `data_quality` 是**按跑批**成立的事实，同一评级日的数千行共享同一个结论，写进行级是把一条事实复制数万遍。它归属 `rating_run`。
- `price_date` 原本用于"校验时不必连表"，但校验"当日是否真有行情"本来就必须连 `daily_quote`，该列价值为零。
- `run_id` 的行级版本标识需求属于 P0-05；当前 `model_version` 单值，`stock_rating` 按 `rate_date` 即可关联到 `rating_run`。

因此关联方式为：

```sql
stock_rating r JOIN rating_run n ON n.as_of_date = r.rate_date
```

P0-05 需要把唯一键改为包含 `model_version`，SQLite 改约束只能建新表并复制数据，届时 `stock_rating` 必然重建一次。把行级版本字段留到那一次一并加入，全流程只重建一次表。

### 4.5 评级引擎改造

改造 `src/astock/rating/engine.py`：

1. `compute_ratings(as_of_date=None, gate_threshold=0.95)`。`as_of_date` 为 `None` 时取 `market_calendar` 中 `is_complete = 1` 的最大日期；显式传入时若该日不存在或未通过门槛，直接报错退出，不静默回退到更早日期。
2. 当前价只能来自 `trade_date = as_of_date`。取不到当日行情的股票排除，写入 `rating_exclusion`，原因 `no_quote_on_as_of`。
3. 动量基准日 = `market_calendar` 中 `is_complete = 1` 且 `trade_date <= as_of_date` 的最近 20 个日期中**最早的那个**（`as_of_date` 本身计入这 20 个）。全市场统一。基准日无行情的股票排除，原因 `no_momentum_base_quote`；不得用邻近日期替代，不得用中位数填充动量分。若可用完整日不足 20 个，报错退出。

   > **口径说明（2026-07-25 修订，必须按此实现）。** 旧实现 `rn IN (1, 20)` 取的是"含当日在内的第 20 个观测"，即跨越 19 个交易间隔。本任务**保留这个观测数约定**，只把"该股票的第 20 条本地记录"换成"全市场的第 20 个完整交易日"。
   >
   > 早先任务单写的"倒序第 20 个且 `< as_of_date`"会跨越 20 个交易间隔，等于把动量窗口拉长一天——那是**因子定义变更**，超出本任务范围，已废除。以 2026-07-20 为例：错误口径得到基准日 2026-06-17，正确口径应为 2026-06-18。
   >
   > "20 日动量"到底该是 20 个观测还是 20 个间隔，两种约定业内都有，属于**歧义而非缺陷**。本任务不做裁决，登记为待办，留给 G3 通过后的因子定义评审。
4. 门槛判定基于 `market_calendar` 中 `as_of_date` 那一行的 `coverage_ratio`。不达标时不写入任何评级，向 `fetch_log` 写入 `task_name = 'rating_gate'`、`status = 'failed'`、`message` 含日期与实际覆盖率，进程退出码 `2`。**不提供 `--force` 或 `--allow-partial` 类绕过开关。**
5. 因子公式、`WEIGHTS`、`RATING_BANDS`、`_percentile_score`、PE 的 9999 处理、质量因子的 median 填充与 gross_margin 降级逻辑**一律保持原样**。本任务只改变"哪些股票进入截面"和"用哪一天的价格"。

`rate_stocks.py` 与 `src/astock/rating/persistence.py` 相应支持 `--as-of YYYY-MM-DD`，并在保存评级的同一事务内写入 `rating_run` 与 `rating_exclusion`。注意 `CLAUDE.md` 的约束：不得嵌套 `with get_conn()`。

### 4.6 数据库变更方式

本次 schema 变更**只新增表，不修改任何已有表**，因此不涉及 `ALTER TABLE`，也不需要重建表。

- `schema.sql` 加入三张新表的完整定义，保证新建库结构正确。
- `migrations/` 同时加入对应的有序脚本，保证已有库能追平。**两边都要写**：只改 `schema.sql` 对已存在的库无效（`CREATE TABLE IF NOT EXISTS` 遇到已有表直接跳过），只写迁移则新建库缺定义，两者迟早漂移。
- `market_calendar` 的历史回填和 4.7 的历史补录必须幂等，重复执行结果一致。
- 回滚方式：三张表均为新增且无其他表引用，`DROP TABLE` 即可完全回退，无需恢复备份。
- 先在生产库副本上执行并在交接中给出实际输出。生产库执行时机由总工程师决定，**研发不得自行对生产库执行**。

### 4.7 历史评级日质量登记

> 本节于 2026-07-25 修订。原判据为"实测覆盖率 < 95%"，与同段"预计 07-21 列入"自相矛盾（07-21 实测 95.75%，在门槛之上），且判据本身选错了口径。修订后不再使用百分比阈值。

**判据：该评级日只要存在一条使用过期价格的评级（`stale_count > 0`），即为 `invalid_stale_price`。**

覆盖率门槛（95%）用于判断"今天的数据是否完整到可以出评级"，因为新引擎会把缺行情的股票排除出截面。历史分类回答的是另一个问题："这批已经产出的旧评级能否用于策略结论"，而旧引擎**不排除**任何股票，它把过期价格当作当日价格写了进去。两个问题判据不同，不能共用同一个百分比。

生产库实测（含脏评级条数）：

| 评级日 | 评级数 | 脏评级数 | 覆盖率 | 分类 |
|---|---:|---:|---:|---|
| 2026-07-09 | 5203 | 9 | 99.83% | `invalid_stale_price` |
| 2026-07-14 | 5204 | 7 | 99.87% | `invalid_stale_price` |
| 2026-07-20 | 5204 | 7 | 99.87% | `invalid_stale_price` |
| 2026-07-21 | 5204 | 221 | 95.75% | `invalid_stale_price` |
| 2026-07-22 | 5204 | 5145 | 1.13% | `invalid_stale_price` |
| 2026-07-23 | 5205 | 2064 | 60.35% | `invalid_stale_price` |

**6 个历史日期全部命中，无一例外。** 判据不是"脏数据比例是否过高"，而是"这一天的横截面是否被污染"：三个因子分都是全市场分位数排名，只要有一只股票用错价格，它在排序中的位置就会挤动其他所有股票的分数。7 条脏数据不是"影响 7 只股票"，而是让那一天全部 5204 个分数都带上轻微偏移。因此不存在"脏一点点还能用"的评级日。

判定 SQL（研发直接使用，不要自行改写口径）：

```sql
SELECT r.rate_date,
       COUNT(*) AS rated_count,
       SUM(CASE WHEN q.code IS NULL THEN 1 ELSE 0 END) AS stale_count,
       ROUND(1.0*SUM(CASE WHEN q.code IS NOT NULL THEN 1 ELSE 0 END)/COUNT(*), 4) AS coverage_ratio
FROM stock_rating r
LEFT JOIN daily_quote q ON q.code = r.code AND q.trade_date = r.rate_date
GROUP BY r.rate_date;
```

为每个日期在 `rating_run` 补录一行，**不修改 `stock_rating` 的任何数据**：

- `model_version` 写 `legacy-unknown`，表明该批评级的模型定义已无法追溯；
- `data_quality` 按上述判据写入；
- `coverage_ratio`、`rated_count` 用上面的 SQL 实测回填；
- `momentum_base_date`、`gate_threshold`、`config_json` 等无法追溯的字段留空。

`legacy_unverified` 类别保留定义但**当前没有任何历史行命中**。它留给 P0-06 重算历史评级后的批次：那批价格是干净的，但在 P0-04 完成前财务数据仍无真实披露日，因此不能算 `verified`。研发本次不得为了"让两个类别都有数据"而调整判据。

`strategy_review.py` 与 `src/astock/evaluation/` 的报告输出改为连接 `rating_run`，默认排除 `data_quality = 'invalid_stale_price'` 的评级日。**排除后可用评级日为 0，报告将没有任何策略结论可算——这是正确结果，不是缺陷。** 报告此时必须显式输出"可用评级日 0 个，全部历史评级已因过期价格作废，等待 P0-02 后产生的新评级"，不得回退到使用全部数据，也不得静默输出空表。

`rating_performance` 表本次不改结构、不重算。

**不重算历史评级。** 无前视的历史重建依赖 P0-04 的财务披露时间，将在 G1、G2 通过后作为独立任务执行。

### 4.8 如何证明"没有夹带公式改动"

> 本节于 2026-07-25 重写。原要求"未被排除且动量窗口未变化的股票，三因子得分必须与旧实现完全一致"**在数学上不可能成立**，已废除。三个因子分都是全市场分位数排名，一旦按本任务要求排除 356 只股票，参与排序的集合、名次和分母全部改变，即使公式一字未动，所有股票的分数也必然变化。这是我的错误，研发的判断正确。

同时，"与旧实现比较"这条路本身走不通：旧实现没有 `as_of_date` 概念，它取的是每只股票**全局最新**的一行，因此在补过数据的库上重跑，结果与当初存库的评级也对不上。旧实现的输出不是按日期可复现的，不能作为比较基准。

改为三条**各自独立、都可证伪**的验证，全部通过才算没有夹带改动：

#### 验证一：打分层逐值一致（同截面对照）

把提交 `1779166` 的旧打分代码冻结为测试专用辅助函数，喂给它**新实现产出的那一份输入 DataFrame**（已完成排除、已算好 `pe_approx` / `mom_20d` / `roe` / `debt_ratio` / `gross_margin`），要求输出的 `value_score`、`momentum_score`、`quality_score`、`total_score`、`rating` 与新实现**逐值完全一致**，不接受浮点近似。

同一份输入、同一套公式，输出必须相同。这一条把横截面变化完全隔离掉，单独锁死 `_percentile_score`、`WEIGHTS`、`RATING_BANDS`、PE 的 9999 处理、median 填充和 gross_margin 降级逻辑。**任何一处公式改动都会让它失败。**

#### 验证二：输入层对源数据可核（不与旧实现比，与数据库比）

对新实现产出的输入 DataFrame 逐行核对：

- `latest_close` 等于 `daily_quote` 中 `(code, as_of_date)` 的 `close`；
- `close_20d_ago` 等于 `daily_quote` 中 `(code, momentum_base_date)` 的 `close`；
- `mom_20d` 由上述两值重算一致；
- `pe_approx` 由 `latest_close` 与 `eps` 重算一致，且 `eps <= 0` 或缺失时恒为 9999。

这一条证明的是"输入取得对"，而不是"输入和以前一样"——以前本来就是错的。

#### 验证三：股票数守恒

```text
stock_basic 总数 = 本次评级数 + Σ 各原因排除数
```

**本任务单不给出这个等式的具体数值。** 它的每一项都随 `as_of_date` 和基准日口径变化，写死在任务单里只会在口径调整时变成过期的错误标准（已发生过一次）。研发实测后填入交接报告，总工程师在验收时独立复核。

差一只都要查清去向，不允许有"不知道为什么没进来"的股票。

> 参考量级（2026-07-25 总工程师实测，仅供对照，**不是验收目标值**）：以 `as_of_date = 2026-07-20`、基准日 `2026-06-18` 计，`5536 = 5177 + 339 + 20`。若你的实现得出不同数字，先核对口径，不要直接套用此处的数。

#### 行为变更报告

在 `docs/architecture/p0-02-behavior-change.md` 中，记录新实现在固定备份库上的行数、`as_of_date`、动量基准日、各档数量、前 20 名和稳定哈希，并说明与旧存量评级的差异来自且仅来自三个来源：

1. 排除了当日无行情或基准日无行情的股票（截面变化 → 全部分位数重排）；
2. 动量基准日从"该股第 20 条本地记录"改为"全市场第 20 个完整交易日"；
3. 固定备份库中含有 07-20 之后补入的行情与财务数据。

**不要试图让新旧分数对上，也不要报告"差异在可接受范围内"。** 差异是必然且巨大的，要求是能逐项解释它从哪来。

#### 执行顺序（不得颠倒）

1. 先完成引擎改造，跑通验证一至验证三。
2. 写行为变更报告，并在 `docs/architecture/ref-001-behavior-comparison.md` 顶部标注该基线已于 P0-02 失效及原因。
3. **最后**才允许改 `tests/integration/test_rating_behavior.py`：把原来的逐行一致断言替换为验证一的同截面对照断言。收益回归测试（`test_performance_matches_legacy_implementation_exactly`）不受本次影响，必须保持通过。

严禁先改测试断言再改代码。

新增测试使用**小型合成 fixture 库**，不依赖生产备份，至少覆盖：as_of_date 解析与显式传入的错误分支、当日无行情股票被排除、动量基准日按"含当日共 20 个完整交易日"取到最早那个、基准日无行情股票被排除、覆盖率不达标时不写评级且退出码为 2、`market_calendar` 回填幂等、新跑批的 `rating_run` 字段写满、历史补录幂等、股票数守恒。

## 五、禁止事项

- 不修改因子公式、`WEIGHTS`、`RATING_BANDS`、缺失值填充策略。
- **不修改任何已有表的结构**：不给 `stock_rating` 增列，不改其唯一键，不重建表；模型版本并存属 P0-05。
- 不修改 `stock_rating` 已有数据。
- 不处理财务数据披露时间（P0-04）。
- 不新增或修改任何抓取器、限流、股票池。
- 不接入外部交易日历数据源。
- 不重算或删除历史评级与 `rating_performance`。
- 不对生产数据库执行变更。

### 如何验证"生产库未被研发改动"（2026-07-25 修订）

**不要用整库 SHA-256 判断。** 该口径已导致一次误报阻塞，原因是它检验了研发无法控制的东西：

- 任何其他进程、会话或用户的日常同步都可能在任意时刻写库；
- `fetch_log` 是**只增的审计表**，每次抓取都会追加行，属正常增长；
- WAL 检查点本身就会改变主库文件字节，即使没有逻辑写入。

改为按表核对业务数据，`fetch_log` 的增长明确允许：

```sql
-- 业务表行数必须与开工时一致
SELECT 'daily_quote', COUNT(*) FROM daily_quote
UNION ALL SELECT 'stock_rating', COUNT(*) FROM stock_rating
UNION ALL SELECT 'financial_indicator', COUNT(*) FROM financial_indicator
UNION ALL SELECT 'rating_performance', COUNT(*) FROM rating_performance
UNION ALL SELECT 'stock_basic', COUNT(*) FROM stock_basic;

-- P0-02 的三张新表在生产库中必须不存在（直到总工程师批准迁移）
SELECT name FROM sqlite_master WHERE type='table'
  AND name IN ('market_calendar','rating_run','rating_exclusion');

-- stock_rating 建表语句必须未变
SELECT sql FROM sqlite_master WHERE name = 'stock_rating';
```

若业务表行数变化或新表意外出现，才是真的越线，停下报告。`fetch_log` 变多不用报告。
- 不新增统一 CLI 业务命令（R4）。
- 不移动运行数据到 `var/`（R5）。
- 不访问外部网络，不安装依赖。
- 不进行与本任务无关的格式化或重命名。

## 六、提交要求

建议拆分为可审查的语义提交：

1. `feat: add market calendar and rating run tables`
2. `fix: align rating to a single as-of trading date`
3. `feat: gate market-wide rating on quote coverage`
4. `docs: record P0-02 behavior change`

每个提交后测试必须可运行。

## 七、必须提交的交付物

- `schema.sql` 新表定义与 `migrations/` 脚本，及在副本上的实际执行输出；
- 改造后的评级引擎与持久化层；
- 新增测试；
- `docs/architecture/p0-02-behavior-change.md` 行为变更报告；
- ADR-0002 若在实施中发现需要调整，提出修订建议而非直接改设计；
- 新备份的 SHA-256 与回滚说明；
- 已知限制与交接说明。

## 八、验收命令

研发须在交接中给出实际输出，至少包含：

```bash
git status --short
python -m unittest discover -s tests -v

# 已有表结构未被改动：以下两条输出必须与变更前完全一致
sqlite3 <副本> "SELECT sql FROM sqlite_master WHERE name = 'stock_rating';"
sqlite3 <副本> "SELECT COUNT(*) FROM stock_rating;"

# 新评级的价格必须同日：以下查询必须返回 0 行
sqlite3 <副本> "
SELECT r.code, r.rate_date
FROM stock_rating r
JOIN rating_run n ON n.as_of_date = r.rate_date AND n.data_quality = 'verified'
LEFT JOIN daily_quote q ON q.code = r.code AND q.trade_date = r.rate_date
WHERE q.code IS NULL;"

# 跑批自证记录
sqlite3 <副本> "SELECT * FROM rating_run ORDER BY run_id DESC LIMIT 3;"
sqlite3 <副本> "SELECT reason, COUNT(*) FROM rating_exclusion GROUP BY reason;"

# 门槛拦截：对不完整日期评级应无写入且退出码为 2
python rate_stocks.py --as-of 2026-07-22 ; echo "exit=$?"

# 历史评级日质量登记
sqlite3 <副本> "SELECT as_of_date, model_version, data_quality, coverage_ratio, rated_count
                FROM rating_run ORDER BY as_of_date;"
```

## 九、总工程师验收标准

1. 新产生的评级中，每条记录在 `daily_quote` 中都存在 `trade_date = rate_date` 的行；上述校验 SQL 返回 0 行。
2. `stock_rating` 的建表语句和行数在变更前后完全一致，证明已有表未被改动。
3. 对 2026-07-22 这类不完整日期发起评级时，不写入任何评级，`fetch_log` 有失败记录，退出码为 2。
4. `rating_run` 可查出本次 `as_of_date`、动量基准日、覆盖率、门槛、评级数与排除数；被评级股票在动量基准日全部有行情。
5. 4.8 的三条验证全部通过：打分层同截面对照逐值一致、输入层对源数据可核、股票数守恒；行为变更报告能逐项解释差异来源。**不以"与旧存量评级逐值一致"作为验收依据**——该要求数学上不成立，已废除。
6. 历史 6 个评级日在 `rating_run` 中全部登记为 `invalid_stale_price`，`stale_count` 与 4.7 表格一致；`strategy_review` 排除后显式报告"可用评级日 0 个"，不回退到使用全部数据。
7. 变更在副本上可前滚，`DROP TABLE` 可完全回退；生产库业务表行数未变、三张新表未出现、`stock_rating` 建表语句未变。**不以整库 SHA-256 作为判据**（见第五节的口径说明）。
8. 全部测试通过，不访问外网，不写生产库。
9. 无超出任务范围的修改。

任一关键项不满足，P0-02 退回返工。通过后进入 G1 数据可信门槛复核；G1 的其余条件由 P0-03、P0-04 补齐，本任务单独通过**不等于** G1 通过。

## 十、验收结论

> 验收日期：2026-07-26　验收人：总工程师

研发提交：`0fb7436`、`71b42ac`、`f9b5096`、`a0a2201`、`11669f9`。

总工程师独立复验：

| 验收项 | 结果 |
|---|---|
| 1. 新评级价格同日 | 通过。副本上校验 SQL 返回 0 行 |
| 2. 已有表未改动 | 通过。`stock_rating` 建表语句未变，迁移前后行数均 31224；`schema.sql` 无 `ALTER`/`DROP`，迁移脚本中 `ALTER TABLE`/`DROP TABLE` 出现次数为 0 |
| 3. 门槛拦截 | 通过。`2026-07-22` 覆盖率 0.0113 < 0.95，退出码 2，`stock_rating` 行数拦截前后均为 5204 |
| 4. 跑批自证 | 通过。`rating_run` 第 7 行完整：`2026-07-24 / rule3f-v1 / verified / 基准日 2026-06-23 / 4988 / 5205 / 0.9583 / 0.95 / 4975 / 561` |
| 5. 三条验证 | 通过。冻结 `1779166` 打分层对同一输入逐值一致；输入对 `daily_quote` 逐行可核；守恒 `5536 = 4975 + 548 + 13` |
| 6. 历史登记 | 通过。6 个日期全部 `invalid_stale_price`，`coverage_ratio` 与总工程师实测一致；`strategy_review` 输出"可用评级日 0 个" |
| 7. 回退与生产库 | 通过。生产库业务表行数与开工时完全一致，三张新表不存在，`integrity_check = ok` |
| 8. 测试 | 通过。15 项全部 OK，不访问外网 |
| 9. 范围 | 通过。`WEIGHTS`、`RATING_BANDS`、`_percentile_score`、PE 9999、median 填充、gross_margin 降级逐字未动；五个兼容入口与 MCP 契约正常 |

**关键交叉验证。** 总工程师独立推导 `as_of = 2026-07-24` 的动量基准日：含当日在内的第 20 个完整交易日为 `2026-06-23`，与研发实现一致。同时与 `as_of = 2026-07-20 → 2026-06-18` 的结果内部自洽（07-22、07-23 为不完整日被跳过，07-21、07-24 推进两个完整日，基准日相应从 06-18 推进到 06-23）。

**P0-02 通过。**

### 登记的遗留项（不阻塞放行）

1. `rating_run.coverage_ratio` 目前承载两种口径：历史补录行是"当日有行情的评级数 / 评级数"，新跑批行是 `market_calendar` 的"当日行情数 / 近似应交易数"。两类行可由 `model_version` 区分，历史行的比率仅作说明用途、不参与门槛，影响有限。P0-05 触及本表时一并归一。
2. Ruff 仍未执行（环境缺失，禁止联网安装），与 REF-001 同一遗留项。
3. `strategy_review` 现输出"可用评级日 0 个"。这是正确状态，可信策略证据须从 P0-02 后的合格评级日重新积累。

### 本任务单的过程问题

P0-02 共发生四次阻塞返工，全部由任务单缺陷引起，无一由实现缺陷引起：

| 次 | 缺陷 | 性质 |
|---|---|---|
| 1 | 4.7 判据与"预计"清单自相矛盾 | 凭印象归类，未逐日实测 |
| 2 | 要求排除股票后因子分与旧实现逐值一致 | 与横截面分位数的定义直接冲突，数学上不可能 |
| 3 | 守恒示例数字未随基准日修正同步更新 | 改动后未全文检查派生值 |
| 4 | 用整库 SHA-256 判断"生产库未被改动" | 选了研发无法控制的不变量，造成虚警 |

共同根因：把推断得来的具体数字写进任务单，而任务单中的每个数字都会被当作验收标准。已采取的结构性措施：任务单区分"实测事实"与"参考量级"，后者不写入、由研发实测填报；生产库完整性改为按表核对。后续任务单沿用此规则。
