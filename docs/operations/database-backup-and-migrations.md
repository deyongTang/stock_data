# 数据库备份与迁移操作手册

> 状态：已启用（P0-01）
> 负责人：研发工程师
> 最后更新：2026-08-02

本手册规定生产 SQLite 数据库的备份、验证和后续迁移操作。生产库是
仓库根目录的 `a_stock.db`；它和运行日志、报告、备份均被 Git 忽略。

## 备份与验证

在仓库根目录运行下列命令。使用 Python 标准库的 SQLite 在线备份 API，
不要在可能写入时直接复制 `.db` 文件。

```bash
mkdir -p var/backups
python - <<'PY'
import sqlite3
from pathlib import Path

source = Path("a_stock.db")
target = Path("var/backups/a_stock_pre_refactor_YYYYMMDD.db")
with sqlite3.connect(source) as src, sqlite3.connect(target) as dst:
    src.backup(dst)
print(target)
PY
sqlite3 a_stock.db "PRAGMA integrity_check;"
sqlite3 var/backups/a_stock_pre_refactor_YYYYMMDD.db "PRAGMA integrity_check;"
shasum -a 256 a_stock.db var/backups/a_stock_pre_refactor_YYYYMMDD.db
ls -lh a_stock.db var/backups/a_stock_pre_refactor_YYYYMMDD.db
```

两条 `integrity_check` 都必须只输出 `ok`。记录执行时间、文件大小和哈希。
恢复演练只在隔离副本上进行，例如将备份复制到临时目录后打开和检查；
不得覆盖生产 `a_stock.db`。

## 迁移操作

新迁移命名为 `migrations/NNNN_description.sql`，NNNN 为递增且唯一的数字。
迁移一旦在共享环境执行，文件不可修改；执行器会保存 SHA-256 并拒绝校验值变化。

先对隔离副本查看状态，再在隔离副本执行：

```bash
cp var/backups/a_stock_pre_refactor_YYYYMMDD.db /tmp/a_stock_migration_trial.db
python migrations/runner.py --db /tmp/a_stock_migration_trial.db --status
python migrations/runner.py --db /tmp/a_stock_migration_trial.db
sqlite3 /tmp/a_stock_migration_trial.db "PRAGMA integrity_check;"
```

`--status`/`--dry-run` 使用只读连接，不创建 `schema_migrations`，不写任何数据。
正常执行时，每个迁移 SQL 与对应的 `schema_migrations` 记录处于同一个事务：
失败会回滚该迁移且不留下成功记录。生产库迁移必须由单独批准的变更任务
执行，并且先完成本节备份与隔离副本验证。

## P0-01 交接记录

执行日期：2026-07-24，备份时间：2026-07-24T21:12:53+0800。

| 项目 | 路径 | 大小 | SHA-256 | `integrity_check` |
| --- | --- | ---: | --- | --- |
| 生产源库（只读检查） | `a_stock.db` | 113,475,584 bytes | `60a14a4dab55486faa8c5b958ebe1b3cfd5c77615804f17622e4c6f22433f861` | `ok` |
| 在线备份 | `var/backups/a_stock_pre_refactor_20260724.db` | 113,475,584 bytes | `a56719b3a4f5b8c4c48beddd474b3f87b2b38602df10e5758956803766686ace` | `ok` |

备份通过 Python SQLite 在线备份 API 创建。源库在任务开始和备份后 SHA-256
均为 `60a14a4dab55486faa8c5b958ebe1b3cfd5c77615804f17622e4c6f22433f861`；
迁移执行器从未指向生产库。自动测试仅使用
`tempfile.TemporaryDirectory()` 内创建的 SQLite 数据库。

## P0-02a 生产应用记录

执行日期：2026-07-31。应用前确认无运行中的数据写入任务，并通过 SQLite online backup API 创建：

| 项目 | 路径 | 大小 | SHA-256 | `integrity_check` |
| --- | --- | ---: | --- | --- |
| 应用前生产库 | `a_stock.db` | 121,528,320 bytes | `ea875b7d10f9040fad8d4600b4a888e9f3cf6f6469d14d3c2d55448ea1990505` | `ok` |
| 应用前在线备份 | `var/backups/a_stock_pre_p002a_20260731.db` | 121,528,320 bytes | `ef578ecd30a70ab8dc3bc26b5b66475548cc052bd5391f088c8238c7c115ff98` | `ok` |

在线备份可能重排 SQLite 内部页，因此文件 SHA 不要求与在线源文件相同；五张关键表的逐行逻辑哈希在备份与源库之间一致。

生产执行顺序为：确认 `0001 pending` → 回填 dry-run → 应用纯 DDL 的 `0001` → 确认 `0001 applied` → 正式回填一次 → 再次 dry-run。结果：

- `rating_run` 从 2 行变为 8 行，新增 6 行均为 `legacy-unknown / invalid_stale_price`；
- 两个 `rule3f-v1 / verified` 日期没有生成 legacy 重复行；
- `stock_rating`、`rating_performance`、`rating_exclusion` 行数和逻辑哈希未变化；
- 未登记评级日为 0，`market_calendar` 与 `daily_quote` 最大日期均为 `2026-07-31`；
- 应用后 `PRAGMA integrity_check` 为 `ok`。

## P0-03 生产应用记录

执行日期：2026-08-01。P0-03 独立复验通过后，使用 SQLite online backup API 创建生产应用前备份；用户随后明确批准执行生产迁移。

| 项目 | 路径 | 大小 | SHA-256 | `integrity_check` |
| --- | --- | ---: | --- | --- |
| 应用前生产库 | `a_stock.db` | 121,528,320 bytes | `57c28a12c3fbe1b0c840eb3422afc2e59d28ef2ef99255130a45304d07906560` | `ok` |
| 应用前在线备份 | `var/backups/a_stock_pre_p003_20260801.db` | 121,528,320 bytes | `57344892a05eee61ce194bab99c16491de962ab294c1858a0fee62de0e4a8797` | `ok` |

隔离副本成功应用并重复检查后，在生产库执行 `python3 migrations/runner.py --db a_stock.db`。结果：

- `0001/0002` 均为 `applied`；`0002` checksum 为 `2836e3375e64f54c53682c45a3489e24ad5f8398e5cb61d15284cce41e851dd6`；
- 新建 `daily_quote_lineage`，应用后为 0 行，没有历史回填；
- `daily_quote`、`market_calendar`、`rating_run`、`rating_exclusion` 的逐表逻辑哈希与应用前完全一致；
- `PRAGMA foreign_key_check` 无异常，`PRAGMA integrity_check = ok`；
- 应用后生产库 SHA-256 为 `0252590b09643d23ba7fc23c94918a9a387c04226f49c47aa513aab0cf09f213`。

## P0-04 生产发布记录

执行日期：2026-08-02。用户明确批准执行 `0003`、巨潮近四期批量披露抓取与存量财务观察登记，并明确发布日不运行评级。执行前确认无 `focus_pool`、财务、行情或评级写任务。

| 项目 | 路径 | 大小 | SHA-256 | `integrity_check` |
| --- | --- | ---: | --- | --- |
| 发布前生产库 | `a_stock.db` | 121,544,704 bytes | `8788b48d435d27a1bb88c185e5dfe6baafbcfd317db4db50a4811206a337c5f3` | `ok` |
| 发布前在线备份 | `var/backups/a_stock_pre_p004_20260802.db` | 121,544,704 bytes | `bff28daebaeb3279063c5b8e27c994b07f20ba537dc6361940c2bd1a835cca6e` | `ok` |
| 发布后生产库 | `a_stock.db` | 300,736,512 bytes | `40f49d8b2f4446cbee42d3cadd6d446c887ce544fa0aacf9913098a30ec2a16d` | `ok` |

执行结果：

- `0001/0002/0003` 均为 `applied`；`0003` checksum 为 `a0871c4aacb8823430c85efb9a5649edf795a5ba675fbb3cd0fcfa52cf6c2c4c`；
- 巨潮只执行 4 次沪深京全市场批量请求，报告期为 `2026半年报,2026一季,2025年报,2025三季`，没有逐股票请求；
- 当前 `financial_disclosure` 为 283,192 行：actual 16,471、estimated 266,703、unresolved 18；
- 当前 `financial_observation` 为 293,950 行：披露抓取生成 actual 16,347，存量登记生成 actual 16,347、estimated 261,256；
- 存量登记 dry-run 为 `rows=277621 actual=16347 estimated=261256 unresolved=18`；两次 `--apply` 均为 `eligible=277603 unresolved=18`；
- 两次 apply 后 `financial_disclosure`、`financial_observation`、`rating_financial_input` 和 `sqlite_sequence` 的行数及逻辑哈希完全一致；
- `daily_quote`、`financial_indicator`、`stock_rating`、`rating_run`、`rating_exclusion`、`market_calendar` 的发布前后行数及逻辑哈希完全一致；
- `rating_financial_input` 仍为 0 行，`stock_rating` 仍为 41,223 行，确认发布日没有运行评级；
- `PRAGMA foreign_key_check` 为 0 条异常，`PRAGMA integrity_check = ok`；
- 固定样本 `000001`、`300750`、`600519` 在 2026-08-02 截面均为 `no_eligible_observation`，在 2026-08-03 截面均选择 2026 一季报 actual observation，符合严格大于门槛。

常规回滚只允许回退代码并保留三张新增表；禁止手工删除表或修改迁移账本。只有出现数据库完整性问题时，才在停止写入并获得单独批准后恢复上述在线备份。
