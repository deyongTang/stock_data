# P0-01：版本保护与数据库迁移框架

> 状态：总工程师验收通过  
> 优先级：P0 / 阻塞后续全部核心改动  
> 设计与验收：总工程师  
> 实施：研发工程师  
> 建议模型：GPT-5.6 Terra，`medium`  
> 预计工期：2–3个工作日
> 验收日期：2026-07-24

## 一、任务目标

在不改变任何业务逻辑和生产数据结构的前提下，为后续仓库重组、时间截面修复和模型版本迁移建立最小安全基础：

1. 建立本地 Git 版本基线。
2. 防止数据库、日志、密钥、缓存和生成报告进入版本库。
3. 为生产数据库创建可恢复、通过完整性校验的离线备份。
4. 建立有序、可重复执行、带校验记录的 SQLite 迁移框架。
5. 提供最小自动测试和操作文档。

## 二、允许修改范围

- 新增 `.gitignore`
- 新增 `migrations/`
- 新增 `tests/` 中与迁移框架直接相关的测试
- 新增 `docs/operations/database-backup-and-migrations.md`
- 更新 `docs/README.md` 的文档索引
- 初始化本地 Git 仓库并创建清晰的基线提交
- 在 `var/backups/` 创建被 Git 忽略的数据库备份

## 三、禁止事项

- 不修改现有业务 `.py` 文件。
- 不修改 `schema.sql`。
- 不对生产 `a_stock.db` 执行任何迁移或写入。
- 不移动现有文件和目录。
- 不安装新的运行时依赖。
- 不调用外部网络或数据接口。
- 不删除数据库、日志、报告或用户文件。
- 不顺手修复评级、抓取或文档中的其他问题。

## 四、实现要求

### 4.1 Git 基线

- 如果当前不是 Git 仓库，初始化默认分支 `main`。
- `.gitignore` 至少覆盖：
  - `a_stock.db`、SQLite WAL/SHM及其他数据库文件
  - `var/`、`logs/`、`reports/`
  - `__pycache__/`、`*.pyc`、pytest/Ruff缓存
  - `.env` 和常见密钥文件
  - macOS `.DS_Store`
- 提交前检查暂存文件，确认没有数据库、日志、密钥或生成报告。
- 建议拆分为“项目基线”和“迁移保护框架”两个语义清晰的提交；如现有 Git 配置不足，报告阻塞，不伪造作者信息。

### 4.2 数据库备份

- 使用 SQLite 在线备份机制或 `.backup`，不得直接在数据库写入期间复制文件。
- 备份写入 `var/backups/`，文件名包含日期和用途，例如：

```text
a_stock_pre_refactor_20260724.db
```

- 对源库和备份库分别执行 `PRAGMA integrity_check`。
- 记录文件大小、校验结果和备份时间。
- 本任务只验证恢复步骤，不覆盖现有生产数据库。

### 4.3 迁移框架

- 迁移文件使用有序命名，例如 `0001_add_example.sql`。
- 迁移执行器必须：
  - 显式接收数据库路径；
  - 按版本号顺序执行未应用迁移；
  - 在同一事务中执行单个迁移并记录结果；
  - 使用 `schema_migrations` 表记录版本、文件名、校验值和执行时间；
  - 重复执行时跳过已应用且校验值一致的迁移；
  - 已应用迁移文件被修改时拒绝继续；
  - 失败时回滚该迁移；
  - 提供只检查、不写入的 dry-run 或 status 模式。
- 生产库不得在本任务中运行迁移执行器。

### 4.4 测试

测试只使用临时 SQLite 数据库，不访问网络，不读取或复制生产数据库。至少覆盖：

1. 两个迁移按顺序成功执行。
2. 重复执行不会重复应用。
3. 已应用迁移被修改后能检测校验值不一致。
4. 失败迁移会回滚，且不会记录为成功。
5. status/dry-run 不修改目标数据库。

## 五、必须提交的交付物

- `.gitignore`
- 迁移执行器及说明
- 自动测试
- 数据库备份与恢复操作手册
- 已通过完整性检查的本地备份
- Git 提交记录或明确的 Git 身份配置阻塞说明
- 一份简短交接记录，包含执行命令和实际结果

## 六、验收命令

研发应在交接中给出实际命令；至少包含以下等价检查：

```bash
git status --short
python -m unittest discover -s tests
python migrations/runner.py --help
python migrations/runner.py --db /tmp/test.db --status
sqlite3 a_stock.db "PRAGMA integrity_check;"
sqlite3 var/backups/a_stock_pre_refactor_20260724.db "PRAGMA integrity_check;"
```

## 七、总工程师验收标准

- 生产 `a_stock.db` 的 schema 和业务数据未发生变化。
- 备份存在、可打开且完整性检查返回 `ok`。
- Git 不追踪任何运行数据或秘密信息。
- 所有迁移测试通过。
- 迁移失败不会留下半完成状态。
- 文档足以让另一名研发在不了解实现细节时安全执行备份、检查和迁移。
- 没有超出任务范围的顺手修改。

任一项不满足，P0-01 不通过，REF-001 不得启动。

## 八、验收结论

研发提交：

- `93ee7b9 chore: establish repository baseline`
- `841cdf3 feat: add SQLite migration safeguards`
- `b6e623b fix: stop tracking runtime logs`

总工程师独立复验结果：

- 迁移测试4项全部通过；
- 生产库与备份库 `PRAGMA integrity_check` 均为 `ok`；
- 生产数据库未执行迁移；
- Git工作区干净；
- 数据库、备份、日志、报告、缓存和密钥均未被Git追踪；
- 运行日志仍保留在本地，仅从Git索引移除；
- 研发未修改业务Python和 `schema.sql`。

P0-01通过，G0工程保护门槛通过，允许下发REF-001。
