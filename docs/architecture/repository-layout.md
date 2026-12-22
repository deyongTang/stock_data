# 仓库目录说明

- **状态**：已更新至 2026-12-22 整理后基线
- **负责人**：总工程师（Antigravity）
- **最后更新**：2026-12-22

---

## 一、生产主线目录与入口（Active Production）

当前唯一生效的生产主线为 **同花顺扶摇单一权威源数据管线**，完全不依赖 `legacy/`：

| 路径 | 职责说明 |
| :--- | :--- |
| `fuyao_prod_sync.py` | 生产主入口：同步 14 张扶摇表 → 执行 fail-closed 质量门禁 → 原子发布日期化报告 |
| `fetch_fuyao.py` | 扶摇 API 连通性预检（`--check`）与基础拉取调试入口 |
| `mcp_server.py` | 本地只读 MCP 工具服务（可选副入口，优先读取最新 `stock_analysis_report_*.md`） |
| `schema_fuyao.sql` | 物理隔离生产库 `var/fuyao_prod.db` 的 14 张表 DDL |
| `src/astock/sources/fuyao.py` | 同花顺扶摇官方 API 客户端（鉴权、信封校验、限流区分、单位换算） |
| `src/astock/sources/fuyao_prod.py` | 生产库同步、确定性指标计算、强校验门禁与报告渲染 |
| `config/watch_pool.json` | 生产监控标的池与宽基基准清单 |
| `prompts/stock_analysis_prompt.md` | 面向 Gemini / ChatGPT / Claude 的精简强模型提示词 |
| `deploy/launchd/` | macOS `launchd` 定时调度模板（`com.stockdata.fuyao-daily.plist` 与包装脚本） |

---

## 二、文档、测试与工程目录

| 路径 | 职责说明 |
| :--- | :--- |
| `docs/` | 唯一正式文档归档中心（含 `architecture/system-design.md` 核心设计图、`decisions/`、`plans/`、`operations/`、`reviews/`） |
| `tests/` | 自动化单元与集成测试套件（当前全量 `199/199 PASS`） |
| `src/astock/` | 核心 Python 包（`sources/` 为当前扶摇主线；`db/`、`financial/`、`llm/`、`ops/`、`rating/`、`evaluation/` 保留用于历史兼容与后续复用） |
| `contracts/`、`migrations/`、`skills/` | 历史协议契约、数据库迁移脚本与代理技能定义 |

---

## 三、历史归档与运行态隔离

| 路径 | 状态与约束 |
| :--- | :--- |
| `legacy/` | 归档 2026-12 前早期免费多源爬虫与旧 Codex 评级阶段的 28 个根目录脚本与配置（通过 `git mv` 保留完整历史，不参与当前生产投喂） |
| `schema.sql` | 保留于根目录仅用于兼容 `src/astock/config.py` 的仓库根定位与历史库回归测试 |
| `.env`、`var/`、`reports/`、`logs/`、`a_stock.db` | 本地密钥、隔离生产库、每日产出报告、运行日志及只读旧库，均已纳入 `.gitignore`，绝不提交至 Git |
