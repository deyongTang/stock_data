# REF-001：建立Python包结构、文档目录与兼容入口

> 状态：待研发执行  
> 优先级：P0 / G0通过后的首项重构  
> 设计与验收：总工程师  
> 实施：研发工程师  
> 建议模型：GPT-5.6 Terra，`medium`；仅在导入链或兼容问题复杂时升至 `high`  
> 预计工期：4–7个工作日

## 一、任务目标

在保持业务行为、数据库内容、CLI参数和MCP契约不变的前提下，建立可维护的Python包和固定文档目录，为后续评级正确性修复提供稳定结构。

本任务是**结构迁移**，不是业务重构。迁移前后评级结果必须一致。

## 二、前置条件

- P0-01已经通过总工程师验收。
- Git工作区必须干净，起点至少包含提交 `966044f`。
- 生产数据库和 `var/backups/a_stock_pre_refactor_20260724.db` 必须存在且完整。
- 开工前阅读：
  - `AGENTS.md`
  - `PROJECT_PLAN.md`
  - `docs/plans/repository-reorganization.md`
  - 本任务书

## 三、目标范围

### 3.1 建立项目骨架

新增：

```text
pyproject.toml
src/astock/
├── __init__.py
├── config.py
├── db/
├── rating/
└── evaluation/
tests/unit/
tests/integration/
docs/architecture/
docs/operations/
docs/research/
docs/governance/
docs/decisions/
config/
deploy/
```

`pyproject.toml` 负责包发现、基础依赖声明以及pytest/Ruff配置。现有 `requirements.txt` 在过渡期保留，不删除。

### 3.2 本次允许迁移的代码

| 当前模块 | 目标模块 | 根目录处理 |
|---|---|---|
| `db.py` | `src/astock/db/connection.py` | 保留兼容包装器，继续导出原公共符号 |
| `rating.py` | `src/astock/rating/engine.py` | 保留兼容包装器和原命令行行为 |
| `rate_stocks.py` 中的评级持久化 | `src/astock/rating/persistence.py` | CLI和LLM编排暂留根目录 |
| `rating_backtest.py` | `src/astock/evaluation/performance.py` | 保留兼容包装器和原CLI |
| `strategy_review.py` | `src/astock/evaluation/reports.py` | 保留兼容包装器和原CLI |

包内代码只能导入 `astock.*`，不得反向导入根目录兼容包装器。兼容包装器可以临时将仓库的 `src/` 加入导入路径，以保证尚未安装包时原命令仍可运行；必须集中实现或保持最小化，并在文档中标记为过渡方案。

本任务不迁移抓取器、`focus_pool.py`、`llm_rating.py`、MCP实现或launchd配置。

### 3.3 配置与路径

`src/astock/config.py` 统一解析项目根目录、数据库和schema路径：

- 默认仍使用当前根目录 `a_stock.db` 和 `schema.sql`。
- 支持通过明确的环境变量将测试指向数据库副本。
- 不依赖当前工作目录。
- 如果配置的数据库不存在，应明确报错或由显式初始化命令创建；普通读操作不得静默创建空库。
- 本任务不移动生产数据库、日志或报告。

### 3.4 文档迁移

使用 `git mv` 保留历史：

| 当前文件 | 目标文件 |
|---|---|
| `PROJECT_PLAN.md` | `docs/plans/project-plan.md` |
| `使用指南.md` | `docs/operations/user-guide.md` |
| `模型选型建议.md` | `docs/governance/model-selection.md` |

根目录 `PROJECT_PLAN.md` 暂保留一个简短入口文件，指向正式计划；其他文档是否保留入口由链接检查结果决定。必须更新 `README.md`、`docs/README.md`、`AGENTS.md`、`CLAUDE.md` 及其他真实引用。

新增：

- `docs/architecture/repository-layout.md`
- `docs/decisions/ADR-0001-python-package-layout.md`

生成报告仍留在被忽略的 `reports/`，本任务不移动或删除用户报告。

### 3.5 配置与部署目录

- 使用 `git mv` 将 `focus_pool.json` 移至 `config/focus_pool.json`。
- 代码必须兼容新位置；不得改变股票池内容。
- `launchd/` 移至 `deploy/launchd/`，但plist中的实际执行入口和日志行为保持不变。
- 更新真实引用路径。

## 四、禁止事项

- 不修改评级公式、权重、评级档位和缺失值处理。
- 不修改任何SQL查询语义或schema。
- 不执行生产数据库迁移。
- 不移动、复制或重建生产数据库。
- 不改变抓取接口、限流和股票池内容。
- 不改变MCP工具名称、参数或返回结构。
- 不新增统一CLI业务命令；统一CLI在R4实施。
- 不删除根目录主要兼容入口。
- 不借机修复评级日期、财务时间截面或其他已知Bug。
- 不访问外部网络，不安装依赖。
- 不进行与本任务无关的格式化或全库改写。

## 五、实现与提交要求

建议拆分为可审查的语义提交：

1. `chore: add Python package scaffold`
2. `refactor: move rating core behind compatibility wrappers`
3. `docs: organize project documentation`

每个提交都应保持测试可运行。移动与行为修改不得混在同一提交；如确需最小兼容改动，必须在交接中逐项说明。

## 六、验证要求

### 6.1 自动测试

- 保留P0-01全部测试。
- 新增包导入、路径解析和兼容包装器测试。
- 单元测试不得访问网络或生产数据库。
- 测试临时数据库必须显式配置。

### 6.2 行为一致性

开工前，使用固定备份库记录以下基线：

- 评级行数和列名；
- 按 `code` 排序后的评级结果稳定哈希；
- 评级日期、各档数量和前20名代码；
- 事后收益模块在固定输入上的结果；
- 主要模块可导入的公共函数。

迁移后在同一备份库上重新计算并比较。评级结果必须逐行一致，不接受“基本一致”或浮点近似变化。

### 6.3 兼容入口

至少验证：

```bash
python -c "import db, rating, rating_backtest, strategy_review"
python rate_stocks.py --help
python rating_backtest.py --help
python strategy_review.py --help
python focus_pool.py --help
python daily_update.py --help
```

会写生产数据的入口只验证 `--help`、导入或在临时数据库上运行，不得为测试触发抓取或生产写入。

### 6.4 静态与文档检查

- `python -m unittest discover -s tests -v` 全部通过。
- 如环境已有Ruff，运行Ruff；如没有，不允许联网安装，记录为待执行。
- 搜索旧文档、配置和部署路径，确认没有失效引用。
- `git status --short` 在交付时必须为空。

## 七、必须提交的交付物

- 可导入的 `astock` 包。
- `pyproject.toml`。
- 根目录兼容包装器。
- 新增测试。
- 文档迁移与索引。
- ADR-0001和目录说明。
- 迁移前后行为对比报告。
- 实际验证命令及输出摘要。
- Git提交记录和已知限制。

## 八、总工程师验收标准

1. 生产数据库哈希和schema未变化。
2. 固定备份库上的评级结果逐行一致。
3. 原入口和MCP契约未破坏。
4. 包内不存在对根目录包装器的反向依赖。
5. 文档可从 `docs/README.md` 找到，链接无明显失效。
6. 全部测试通过且不访问外网。
7. Git提交粒度清晰，运行数据仍未被追踪。
8. 没有超出任务范围的业务修复或设计扩张。

任一关键项不满足，REF-001退回返工；通过后才允许启动P0-02。

## 九、验收结论

> 验收日期：2026-07-25　验收人：总工程师

研发提交：

- `8a5f156 chore: add Python package scaffold`
- `e01c820 refactor: move rating core behind compatibility wrappers`
- `00d11ad docs: organize project documentation`
- `d336519 fix: make astock runtime paths explicit`
- `cfca66a test: add REF-001 behavior regression coverage`
- `4fd8bde test: pin performance regression baseline`
- `026d3d7 docs: complete REF-001 acceptance documentation`

总工程师独立复验结果：

| 验收项 | 结果 |
|---|---|
| 生产库 schema 与数据未变化 | 通过。`PRAGMA integrity_check` 为 `ok`；11 张业务表与基线一致；无迁移记录表，说明未对生产库执行任何迁移；`schema.sql` 自 `93ee7b9` 以来无提交 |
| 固定备份库评级结果逐行一致 | 通过。备份 SHA-256 与报告一致；评分哈希 `e9ccb37f…` 与收益哈希 `ea2ec297…` 均由测试重新校验 |
| 原入口与 MCP 契约未破坏 | 通过。`db`/`rating`/`rating_backtest`/`strategy_review` 可导入；五个脚本 `--help` 全部正常；`mcp_server.py` 自基线仅有 `schema_path()` 一处路径改动，工具名、参数与返回结构未变 |
| 包内无对根目录包装器的反向依赖 | 通过。`src/` 下无任何根模块导入 |
| 文档可从 `docs/README.md` 找到 | 通过。旧路径引用仅存在于计划/任务文档的迁移映射表中，属预期 |
| 测试全部通过且不访问外网 | 通过。`python -m unittest discover -s tests -v`：11 项全部 OK，耗时 7.5 秒 |
| Git 提交粒度清晰、运行数据未被追踪 | 通过。工作区干净；`.db`/`logs/`/`reports/`/`var/` 均未入库 |
| 无超范围修改 | 通过。评分公式、权重、档位、SQL 语义与抓取逻辑均未变动 |

**REF-001 通过。R1、R2 完成，允许启动 P0-02。**

遗留事项（不阻塞放行，登记跟踪）：

1. Ruff 未执行，环境缺失且禁止联网安装，顺延至有依赖环境时补做。
2. 根目录兼容包装器按计划保留至 R4 部署切换稳定后再删。
3. 运行数据仍在根目录 `a_stock.db`/`logs/`/`reports/`，按计划属 R5 范围。
4. `tests/integration/test_rating_behavior.py` 的哈希基线绑定的是**缺陷实现**，P0-02 修复后必然失效，处置方式已在 P0-02 任务单中规定，研发不得自行删除。
