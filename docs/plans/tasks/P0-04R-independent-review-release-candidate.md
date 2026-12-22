# P0-04R：研发接管、独立复验与生产发布候选

> 状态：已下发，立即执行  
> 优先级：P0 / 当前唯一研发任务  
> 下发日期：2026-08-01  
> 任务角色：研发工程师  
> 设计、验收与发布决策：架构师  
> 预计工期：0.5–1 个工作日

## 一、任务目标

研发正式接管当前工作区中的 P0-04 实现，逐项核对设计、代码、迁移、测试和副本证据，修复发现的实现缺陷，形成可以提交架构师验收的生产发布候选。

本任务不是重复设计 P0-04，也不是启动 P0-05。核心问题只有一个：当前实现是否可以安全发布到生产，并在下一个完整交易日稳定生成可追溯评级。

依据：

- [ADR-0004](../../decisions/ADR-0004-financial-point-in-time.md)
- [P0-04 原任务单](P0-04-financial-point-in-time.md)
- [P0-04 研发评审稿 v2](../../reviews/P0-04-研发评审稿-v2.md)
- [P0-04 当前交付与副本验收](../../reviews/P0-04-研发交付与副本验收.md)

## 二、角色边界

研发负责阅读、质疑、编码修正、测试和交付记录。架构师只负责解释设计边界、审查结果、验收和生产发布决策，不替研发完成实现。

不要默认当前代码正确。交付报告中的数字只能作为待复核证据，必须从代码和命令结果独立验证。

## 三、必做检查

### 3.1 设计与结构

逐项核对 `migrations/0003_add_financial_point_in_time.sql` 与 `schema.sql`：

1. 迁移只含 DDL，不含历史数据写入；
2. 三张新表的 CHECK、UNIQUE、FK 和索引与 ADR 一致；
3. `financial_disclosure` 只外键到 `stock_basic`；
4. 迁移失败可完整回滚，重复执行不会改变结果；
5. `schema.sql` 与迁移没有结构漂移。

### 3.2 财务观察链路

重点审查：

1. 值哈希固定字段顺序、NULL 归一和 `.17g` 数值规范化；
2. actual 不会被 estimated/unresolved 降级；actual 日期修正会追加新证据版本；
3. `fetch_financial.py` 的兼容表写入与 observation 写入确实处于同一事务；
4. disclosure 先到、indicator 后到和反向顺序均可工作；
5. 非标准报告期只记录 unresolved，不猜日期；
6. backfill 默认只读，`--apply` 才写入，首次观察时间不伪造；
7. backfill 连跑两次不仅不增行，还不得推进 `sqlite_sequence` 或改变任一新表逻辑哈希；
8. `--codes` 只限制落库，不会把巨潮批量接口放大为逐股票请求。

### 3.3 评级与审计

重点审查：

1. `as_of_date` 必须严格晚于 disclosure date 和 first observed date；
2. 同报告期重述不得泄漏到首次观察之前；
3. 先选当时可用的最大报告期，再选该报告期最新可用版本；
4. 无观察时不得回退 `financial_indicator`，必须记录 `no_eligible_observation`；
5. `stock_rating`、`rating_run`、`rating_exclusion`、`rating_financial_input` 原子保存；
6. 同日重跑能完整替换财务输入，不残留旧引用；
7. 报告在收益结论前明确显示 actual、estimated、missing 和未登记旧跑批；
8. 权重、档位、评分公式、价格时间截面和旧冻结样本结果不变。

### 3.4 运营风险

必须给出明确结论：

1. 当前生产库仍为 `0003 pending` 时，现有定时任务是否会触发新版 `fetch_financial.py` 并失败；
2. 生产迁移、巨潮披露抓取、存量登记、首次新评级的正确顺序；
3. 首次登记当天财务观察不可用于评级的运营表现；
4. 发布失败后的恢复方案，以及是否需要恢复数据库备份或仅回退代码；
5. 发布后首个交易日必须核验的表、计数和日志。

## 四、测试与副本验收

所有自动测试不得访问网络或生产数据库：

```bash
python3 -m unittest discover -s tests -v
python3 -m compileall -q fetch_financial.py fetch_financial_disclosure.py \
  backfill_financial_observations.py src/astock tests
git diff --check
```

必须重新创建生产在线副本，不复用已有临时副本。在新副本执行：

```bash
python3 migrations/runner.py --db <副本> --status
python3 migrations/runner.py --db <副本>
python3 migrations/runner.py --db <副本> --status
python3 backfill_financial_observations.py --db <副本>
python3 backfill_financial_observations.py --db <副本> --apply
python3 backfill_financial_observations.py --db <副本> --apply
```

验收至少记录：

- 迁移前后 ledger；
- `financial_disclosure`、`financial_observation`、`sqlite_sequence` 两次 apply 后的行数和逻辑哈希；
- `daily_quote`、`financial_indicator`、`stock_rating`、`rating_run` 的迁移前后逻辑哈希；
- `PRAGMA integrity_check` 和 `PRAGMA foreign_key_check`；
- 三只样本在首次观察日前、观察日当天、下一可用截面的 observation 与 selection status。

已有真实巨潮冒烟已完成，本任务默认不重复联网。如果代码审查发现真实字段兼容性疑点，先在报告中说明新增验证目的，由架构师决定是否批准联网。

## 五、允许修改范围

- P0-04 原任务允许的代码、迁移、测试和文档；
- 本任务交付报告；
- 为修复明确 P0-04 缺陷所必需的最小兼容入口。

任何超出上述范围的修改，先写明理由和影响，等待架构师拍板。

## 六、禁止事项

- 不执行生产 `0003`；
- 不在生产库运行披露抓取、回填或评级；
- 不启动 P0-05，不修改 `stock_rating` 唯一键；
- 不调整因子、权重、档位或缺失值公式；
- 不重算、删除或覆盖历史评级和收益；
- 不全市场逐股票请求任何数据源；
- 不以测试通过代替代码审查；
- 不提交与 P0-04 无关的格式化或重构。

## 七、交付物

新增：

`docs/reviews/P0-04R-研发独立复验报告.md`

报告必须包含：

1. 结论：`GO` 或 `NO-GO`；
2. 按严重级别列出的发现、证据和处理结果；
3. 实际修改文件清单及每项修改原因；
4. 51 项及新增测试结果；
5. 全新生产副本的完整验收数字与哈希；
6. 生产发布命令顺序、预计耗时、观察窗口和回滚步骤；
7. 仍需架构师拍板的事项；没有则明确写 0 项。

若结论为 `NO-GO`，必须说明阻断生产的最小条件，不能顺带扩展需求。

## 八、完成定义

研发提交复验报告后停止，不自行执行生产发布，也不开始下一个任务。架构师将基于代码、测试和副本证据独立验收；只有架构师验收通过并获得用户明确生产批准，才允许执行 P0-04 发布。
