# 仓库目录说明

> 状态：REF-001 验收返工中
> 最后更新：2026-07-24

业务核心代码位于 `src/astock/`：`db/` 负责连接与初始化，`rating/` 负责计算与持久化，`evaluation/` 负责事后收益与报告。包内只允许导入 `astock.*`。

根目录的 `db.py`、`rating.py`、`rating_backtest.py` 和 `strategy_review.py` 是临时兼容包装器。它们仅将未安装源码树的 `src/` 加入导入路径，并重导出原有公共符号；不含业务实现。`rate_stocks.py` 仍是旧 CLI/LLM 编排入口，但评级持久化已在 `astock.rating.persistence`。

源码树或 editable 安装默认使用仓库根目录的 `a_stock.db` 与 `schema.sql`，与当前工作目录无关。普通 wheel 不猜测项目根目录：应设置绝对路径的 `ASTOCK_PROJECT_ROOT`，或分别设置 `ASTOCK_DB_PATH` 与 `ASTOCK_SCHEMA_PATH`。普通读写入口在数据库不存在时会明确失败，只有 `init_db()` 会在显式路径和存在的 schema 下创建库。

正式文档位于 `docs/`；重点池配置位于 `config/focus_pool.json`；LaunchAgent 文件位于 `deploy/launchd/`。生产数据库、备份、日志和生成报告仍属于被忽略的运行数据，未在本任务中移动。
