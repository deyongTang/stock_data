# 数据库备份与迁移操作手册

> 状态：已启用（P0-01）
> 负责人：研发工程师
> 最后更新：2026-07-24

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
