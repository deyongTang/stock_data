# P0-02a：数据回填与 DDL 分离，补齐质量登记

> 状态：已验收并生产应用（2026-07-31）
> 优先级：P0 补丁 / P0-03 之前
> 设计与验收：总工程师
> 实施：研发工程师
> 依据：[ADR-0002](../../decisions/ADR-0002-point-in-time-rating-date.md)、[P0-02 任务单](P0-02-as-of-date-and-coverage.md)
> 建议模型：GPT-5.6 Terra，`medium`
> 预计工期：0.5–1 个工作日

## 一、任务目标

P0-02 的代码已在生产库生效并产出了第一次合格评级，但它的**数据回填从未执行**。本任务把数据回填从迁移脚本中拆出来，做成独立、幂等、带护栏的命令，并让质量排除从"静默"变为"显式"。

本任务不改变 P0-02 已验收的对齐逻辑、门槛逻辑和任何因子定义。

## 二、生产现状（2026-07-31 总工程师实测）

```
$ python migrations/runner.py --db a_stock.db --status
0001 pending
```

三张新表已存在于生产库，但迁移状态是 `pending`——它们是 `daily_update.py` 调用 `init_db()` 时由 `schema.sql` 建出来的，迁移执行器从未运行，`schema_migrations` 账本表不存在。

因此迁移脚本里的两段回填从未执行：`rating_run` 已有两行合格跑批（2026-07-24、2026-07-29，`data_quality = verified`），另有 6 个历史评级日的质量登记完全缺失。派生的行情条数由执行时查询，不固化为长期常量。

## 三、三个必须修的问题

### 3.1 数据回填寄生在迁移里，执行时机不可控

`schema.sql` 与 `migrations/0001` 都定义这三张表。DDL 重复是安全的（幂等），但**数据回填放在迁移里就不安全**：它的执行取决于"表还不存在"，而表可以被 `init_db()` 抢先建出来，于是回填被静默跳过，且没有任何地方报错。

这是 P0-02 确立的"schema.sql 和 migrations 两边都要写"规则的一个洞，本任务修补它。

### 3.2 迁移脚本现在已不能原样执行

`0001` 的历史回填是 `GROUP BY r.rate_date` 扫全表。`stock_rating` 现在含有 2026-07-24 和 2026-07-29 的合格评级，会被判成 legacy 并与对应的 `rule3f-v1 / verified` 行并存——**合格跑批会被同时登记成 legacy**。

该脚本按"在任何新评级产生之前执行"编写，此前提已不成立。

### 3.3 质量排除是静默的，不是显式的

`src/astock/evaluation/reports.py` 的 `load_performance` 用 `JOIN rating_run r ON r.as_of_date = p.rate_date`（内连接）。历史评级日没有登记行，因此被连接直接丢弃——结果**看起来**正确（不会用到脏数据），但 `excluded_dates` 统计的是 `data_quality = 'invalid_stale_price'` 的行数，当前为 0。

报告于是会显示"排除 0 个日期"，而实际上 6 个日期被无声丢掉了。这违反 P0-02 任务单"不得静默"的要求：使用者无法区分"没有脏数据"和"脏数据被悄悄丢了"。

## 四、目标范围

### 4.1 迁移 `0001` 改为 DDL only

删除 `0001_add_rating_date_quality_tables.sql` 中的两段 `INSERT ... SELECT`，只保留三个 `CREATE TABLE IF NOT EXISTS`。

该迁移在生产库状态为 `pending`，未被任何持久数据库应用过，因此修改它不会触发执行器的校验值冲突。修改后在生产库执行时，DDL 因表已存在而全部 no-op，作用是**把账本补上**，让 `schema_migrations` 记录 `0001` 已应用。

### 4.2 新增独立幂等的回填命令

在 `src/astock/rating/` 下新增回填能力，并提供一个薄命令行入口。它负责两件事：

**（a）刷新 `market_calendar`** —— 复用 `engine.refresh_market_calendar`，不要重写第二份派生逻辑。

**（b）补录历史评级日的质量登记**，护栏如下：

- 只处理 `stock_rating` 中存在、而 `rating_run` 中**没有任何 `data_quality = 'verified'` 行**的 `rate_date`；这项保护同时覆盖 2026-07-24 和 2026-07-29；
- 判据沿用 P0-02 4.7：`stale_count > 0` → `invalid_stale_price`，否则 `legacy_unverified`；
- `model_version` 写 `legacy-unknown`；
- 重复执行结果完全一致。

命令必须能在指定数据库上运行（供副本验证），不得默认指向生产库执行写操作。

### 4.3 让日历跟上数据

`market_calendar` 曾只在 `compute_ratings` 内部刷新，因此不跑评级时会滞后。这是最初发现的问题背景；当前生产事实以查询为准，2026-07-29 已有 `verified` 评级，不能再表述为“未记录、未评级”。

在 `daily_update.py` 抓完行情后调用一次日历刷新。注意 `CLAUDE.md` 的约束：不得嵌套 `with get_conn()`。

不要在 `daily_update.py` 中触发评级——按项目规则，定时数据任务只负责取数与自检。

### 4.4 让排除变成显式的

改造 `reports.py` 的 `load_performance`：

- 分别统计并输出**三个数**：登记为 `invalid_stale_price` 而排除的日期数、**因缺少质量登记而排除的日期数**、可用日期数；
- 报告正文必须同时呈现这三个数，不得只显示可用日期数；
- 保持"可用评级日为 0 时显式说明"的既有行为。

排除机制本身不变，改的是它必须自证。

### 4.5 补充 ADR-0002

追加一节说明：DDL 可以在 `schema.sql` 与 `migrations/` 中重复声明；**数据回填不得寄生在迁移脚本中**，必须实现为独立、幂等、可重复执行的命令。原因写清楚：迁移的执行取决于对象是否已存在，而对象可能被其他初始化路径抢先创建，导致回填被静默跳过且无处报错。

## 五、禁止事项

- 不修改 `stock_rating` 的结构或任何已有数据。
- 不修改因子公式、`WEIGHTS`、`RATING_BANDS`、缺失值处理。
- 不修改覆盖率门槛阈值，不修改 P0-02 已验收的 `as_of_date` 对齐与动量基准日逻辑。
- 不重算历史评级，不改 `rating_performance` 结构。
- **不对生产库执行迁移、回填或评级**——生产库的执行由总工程师负责。
- 不新增统一 CLI 业务命令（R4），不移动运行数据（R5）。
- 不联网，不安装依赖。
- 不进行与本任务无关的格式化或重命名。

## 六、提交要求

建议拆成：

1. `refactor: make 0001 migration DDL only`
2. `feat: add idempotent rating registry backfill`
3. `fix: refresh market calendar after daily update`
4. `fix: report rating exclusions explicitly`
5. `docs: separate data backfill from schema migrations`

## 七、验收命令

在生产库**副本**上执行并给出真实输出：

```bash
python -m unittest discover -s tests -v

# 账本补齐：应显示 0001 applied
python migrations/runner.py --db <副本> --status
python migrations/runner.py --db <副本>
python migrations/runner.py --db <副本> --status

# 回填连跑两次，两次输出与结果必须一致
<回填命令> --db <副本>
<回填命令> --db <副本>

# 质量登记：历史日期应为 invalid_stale_price，2026-07-24 只应有一行 verified
sqlite3 <副本> "SELECT as_of_date, model_version, data_quality, rated_count
                FROM rating_run ORDER BY as_of_date, model_version;"

# 日历应覆盖到 daily_quote 的最新日期
sqlite3 <副本> "SELECT MAX(trade_date) FROM market_calendar;"
sqlite3 <副本> "SELECT MAX(trade_date) FROM daily_quote;"

# 排除必须显式
python strategy_review.py   # 指向副本运行
```

## 八、总工程师验收标准

1. `0001` 只含 DDL；在副本上执行后 `--status` 显示已应用，`stock_rating` 行数不变。
2. 回填命令连续执行两次，`rating_run`、`rating_exclusion`、`market_calendar` 三表内容完全一致。
3. 每个历史评级日按 `stale_count > 0` 判据正确登记；**2026-07-24 和 2026-07-29 均只保留 `rule3f-v1 / verified`，不出现 `legacy-unknown` 重复行**。
4. `market_calendar` 最大日期等于 `daily_quote` 最大日期。
5. `strategy_review` 同时报告四个数：因 `invalid_stale_price` 排除的日期数、因缺少登记排除的日期数、质量登记可用日期数、实际具有成熟收益并进入分析的日期数；数据为空时也必须先披露。
6. 全部测试通过且不访问外网；新增测试覆盖护栏（已有 `verified` 登记的日期不被重复登记）与幂等性。
7. 生产库业务表行数未变，未被执行迁移、回填或评级。
8. 无超出任务范围的修改。

## 九、总工程师生产应用记录

2026-07-31 经用户批准后，总工程师完成生产应用：

- 终止并确认退出自 2026-07-23 遗留的 `daily_update.py` 进程；
- 创建在线备份 `var/backups/a_stock_pre_p002a_20260731.db`，大小 121,528,320 bytes，SHA-256 为 `ef578ecd30a70ab8dc3bc26b5b66475548cc052bd5391f088c8238c7c115ff98`，`integrity_check=ok`；
- 生产库应用迁移 `0001`，账本 checksum 为 `b45e214c30ce7f06d68eeb04cf81076b443a57b664032add169cb21537b028a0`；
- dry-run 确认 6 个历史日期待登记、2026-07-24 与 2026-07-29 两个 `verified` 日期跳过；
- 正式回填一次，`rating_run` 从 2 行增至 8 行；再次 dry-run 时 8 个日期全部跳过；
- 6 个历史日期均登记为 `legacy-unknown / invalid_stale_price`，未登记日期数和 verified/legacy 重叠日期数均为 0；
- `stock_rating`、`rating_performance`、`rating_exclusion` 的行数与逻辑哈希在应用前后完全一致；
- `market_calendar` 与 `daily_quote` 的最大日期均为 `2026-07-31`；
- 生产只读报告输出质量统计 `6 / 0 / 2 / 0`，没有生成策略有效性结论。

生产应用后 `PRAGMA integrity_check` 为 `ok`。2026-07-29 的合格评级已存在，未执行补评或历史重算。
