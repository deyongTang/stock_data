# 仓库目录说明

- **状态**：已更新至 2026-12-28 生产基线（M0–M5 + 零 API 全自动交易与红队复盘闭环）
- **负责人**：总工程师（Antigravity）
- **最后更新**：2026-12-28

---

## 一、生产主线目录与入口（Active Production）

当前生产主线采用 **「同花顺扶摇权威主源 + 富途 OpenAPI 物理隔离增量 + 多账户客观模拟盘 + 免费 Google Apps Script 云端桥接」**，完全不依赖 `legacy/`：

| 路径 | 职责说明 |
| :--- | :--- |
| `fuyao_prod_sync.py` | 个股生产主入口：双源同步 → 单股停牌隔离门禁 → 原子发布 v3 底稿 |
| `etf_prod_sync.py` | C 线 ETF 主入口：8 只跨资产 ETF 行情/净值/折溢价/指标/分红同步与底稿发布 |
| `paper_trade.py` | 多账户模拟盘主入口：同步 Excel 自选、防串户与 `09:25` 截单审计、OHLC 撮合、周频续挂与止损守护、除权除息、导出 5-Sheet 实时公式 Excel 与 SQLite 热备 |
| `paper_review.py` | 严格只读客观复盘引擎：三线收益/超额/卡玛/换手、T+5 事后检验与 `(model, prompt_version)` 切片 |
| `deliver_prod_report.py` | 云盘冷热分离归档、邮件分发、脱敏故障告警与 Futu 密钥过期巡检 |
| `watchlist.py` | 合并核心池与各账户 Excel 个人自选股，生成动态监控池 `var/active_watch_pool.json` |
| `fetch_fuyao.py` / `fetch_futu.py` | 扶摇与富途 API 鉴权连通性预检（`--check`）及只读接口探测 |
| `mcp_server.py` | 可选本地只读 MCP 工具服务（校验 `latest.json` SHA-256 后返回生产底稿） |
| `schema_fuyao.sql` | `var/fuyao_prod.db` DDL（14 张扶摇表 + 5 张富途物理隔离表） |
| `schema_etf.sql` | `var/fuyao_etf.db` DDL（8 张跨资产 ETF 权威表含分红） |
| `schema_paper.sql` | `var/paper_ledger.db` DDL（10 张模拟盘账本与公司行为表） |
| `src/astock/sources/` | `fuyao.py`、`fuyao_prod.py`、`fuyao_etf.py`、`futu*.py` 双源同步与门禁核心 |
| `src/astock/paper/` | `engine.py`、`excel_book.py`、`exporter.py`、`profiles.py`、`reviewer.py`、`backup.py` |
| `src/astock/delivery/` | `prod_delivery.py`（Google Drive 冷热归档、邮件投递、告警与密钥巡检） |
| `config/` | `watch_pool.json`（个股核心池）、`etf_pool.json`（8 只 ETF 池）、`paper_accounts.json`（5 账户 100 万 / 上限 20 只 / 3 基准 / 风控与费率） |
| `prompts/` | `SKILL.md`（v1.1）、`SKILL_ETF.md`（v1.1）、`weekly_review_prompt.md`（七节红队与月度评估）、`PROMPT_模拟盘通用提示词.md`（v1.1）、`PARTNER_GUIDE.md` 等 |
| `deploy/launchd/` | macOS `launchd` 工作日 19:00 调度模板（`com.stockdata.fuyao-daily.plist` 与 `run_fuyao_daily.zsh`） |
| `deploy/gas/bridge_orders_to_inbox.gs` | 零 API Token Google Apps Script 云端四通道桥接器（纯文本保留 / Doc 转 JSON / Gmail 订单路由 / 周六复盘归档与经验台账沉淀 / 08:50 缺单巡检） |

---

## 二、文档、测试与工程目录

| 路径 | 职责说明 |
| :--- | :--- |
| `docs/` | 唯一正式文档归档中心（含 `architecture/system-design.md` 端到端业务流程与不变量、`operations/`、`academy/`、`decisions/`、`plans/`、`reviews/`） |
| `tests/` | 自动化单元与集成测试套件（`tests/unit/` 共 282 项用例，覆盖撮合边界、除权除息、停牌隔离、防串户及 GAS 纯函数回归） |
| `contracts/`、`migrations/`、`skills/` | 历史协议契约、数据库迁移脚本与代理技能定义 |

---

## 三、历史归档与运行态隔离

| 路径 | 状态与约束 |
| :--- | :--- |
| `legacy/` | 归档 2026-12 前早期免费多源爬虫与旧 Codex 评级阶段的 28 个根目录脚本与配置（保留完整 Git 历史，不参与生产主线） |
| `schema.sql` | 保留于根目录仅用于兼容 `src/astock/config.py` 仓库根定位与历史库回归测试 |
| `.env`、`var/`、`reports/`、`logs/`、`a_stock.db` | 本地密钥、隔离生产库、每日产出报告、运行日志及只读旧库，均已纳入 `.gitignore`，绝不提交至 Git |
