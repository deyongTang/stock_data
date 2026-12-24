# A 股权威事实底座与大模型投研辅助系统（stock_data）

面向严肃个人投研的 **A 股确定性双源数据管线与大模型分析底稿系统**。  
当前生产主线以 **同花顺扶摇官方金融 API** 作为 A 股唯一权威主源，叠加 **富途 OpenAPI** 物理隔离增量补充（原生股本/换手、主力资金流、筹码分布、卖方一致预期、A+H 联合估值与南向资金、海外同行映射及汇率），经独立生产库（`var/fuyao_prod.db`，19 张隔离表）与 fail-closed 质量门禁，每个交易日盘后原子发布日期化底稿（`stock_analysis_report_YYYYMMDD.{md,json}` + `latest.json` 清单），交由顶级强模型（Claude Opus / GPT / Gemini）分别执行 **A 线（日频盯盘→明日操作单）** 与 **B 线（周频趋势→未来 1–4 周配置单）** 投研决策。

> **核心原则**：宁缺毋滥，绝不喂脏数据。本地管线 **100% 确定性 Python 实现（零本地大模型调用、零主观打分）**；上游 `null` 与富途 `0`-as-missing 统一保留为 `—`，严禁补零；富途 A 股股息字段已禁用，绝不覆盖扶摇；富途异常自动降级，绝不阻断扶摇主线发布。系统不承诺收益，先通过客观成绩单验证效果。

---

## 一、核心架构总览

```mermaid
flowchart LR
    FY["同花顺扶摇 API (A股权威主源)"] --> SYNC["fuyao_prod_sync.py (确定性 Python)"]
    FT["富途 OpenAPI (物理隔离增量补充)"] -. "可选/降级不阻断" .-> SYNC
    SYNC --> DB[("var/fuyao_prod.db (14张扶摇主表 + 5张富途隔离表)")]
    DB --> GATE{"Fail-Closed 质量门禁 (目标交易日/防前视/新鲜度)"}
    GATE -->|"PASS (原子发布)"| REPORT["stock_analysis_report_YYYYMMDD.md / .json + latest.json"]
    GATE -->|"FAIL (熔断)"| KEEP["拒绝发布, 保留既有报告与 latest.json"]
    REPORT --> CLOUD["云盘同步 / 本地直读"]
    PROMPT["prompts/stock_analysis_daily_prompt.md (A线) / weekly_prompt.md (B线)"] --> LLM["顶级强模型 (Opus / GPT / Gemini)"]
    CLOUD --> LLM
    WEB["联网核验 (宏观 / 现货价 / 解禁明细)"] --> LLM
    LLM --> USER["顶部可执行操作单 + 深度研报 + JSON决策账本"]
```

完整架构设计图见：**[系统核心架构与设计图](docs/architecture/system-design.md)**；后续阶段路线图见：**[v2/v3 分阶段开发执行计划](docs/plans/v2-execution-plan-2026-12.md)**。

---

## 二、全仓入口职责对照表

| 入口脚本 | 目标数据库 | 是否联网 | 是否写库 | 输出目录 | 用途与边界 |
| :--- | :--- | :---: | :---: | :--- | :--- |
| `fuyao_prod_sync.py` | `var/fuyao_prod.db` | 是（`--validate-only` 离线） | 是（`--validate-only` 只记审计） | 全池 `reports/prod/`；`--codes` 自动隔离至 `reports/adhoc/` | **【生产唯一主入口】** 双源同步、强校验门禁、原子发布底稿与 `latest.json` |
| `fetch_futu.py` | 无 | 是 | 否 | 终端标准输出 | 富途 OpenAPI AppKey 鉴权检查（`--check`）与只读接口探测（`--probe`） |
| `fetch_fuyao.py` | 默认 `a_stock.db`（写归档库需 `--allow-legacy-db`） | 是（`--brief-only` 离线） | `--brief-only` 否；其余仅推荐写独立 `--db` | `--brief-out` 指定路径 | 扶摇接口连通性检查（`--check`）与历史归档库离线导出/独立调试 |
| `mcp_server.py` | `a_stock.db`（只读 `mode=ro`）+ `reports/prod/latest.json` | 否 | **否（严格只读）** | 无 | 可选本地只读 MCP 服务（校验 `latest.json` 摘要后返回最新生产底稿） |
| `legacy/*` | `a_stock.db` | 视脚本 | 视脚本 | 无 | 2026-12 前历史爬虫与旧规则评级脚本归档，禁止主线依赖 |

---

## 三、目录结构

```text
stock_data/
├── README.md                                # 项目总览、入口表与快速开始
├── .env.example                             # 扶摇 + 富途 OpenAPI 鉴权模板
├── fuyao_prod_sync.py                       # 【生产主入口】双源同步 + 门禁校验 + 原子发布
├── fetch_futu.py                            # 【富途工具】鉴权校验与只读探测
├── fetch_fuyao.py                           # 【调试工具】扶摇连通性检查与独立库拉取
├── mcp_server.py                            # 【可选副入口】本地严格只读 MCP 服务
├── schema_fuyao.sql                         # 【生产库表】14 张扶摇主表 + 5 张富途隔离表
├── config/
│   └── watch_pool.json                      # 监控股池、宽基基准、A+H 对照与海外映射配置
├── prompts/
│   ├── stock_analysis_prompt.md             # A/B 双轨个股提示词总索引
│   ├── stock_analysis_daily_prompt.md       # A 线：每日盘后看盘 → 明日操作单
│   └── stock_analysis_weekly_prompt.md      # B 线：每周趋势复盘 → 未来 1–4 周配置单
├── deploy/launchd/
│   ├── com.stockdata.fuyao-daily.plist      # macOS launchd 每日 19:00 定时调度模板
│   └── run_fuyao_daily.zsh                  # 带防重入文件锁与非交易日跳过的执行脚本
├── src/astock/sources/
│   ├── fuyao.py                             # 扶摇官方 API 基础客户端
│   ├── fuyao_prod.py                        # 生产同步、强校验门禁、v2/v3 渲染与清单发布
│   ├── futu.py                              # 富途 OpenAPI Ed25519/RSA-SHA256 只读签名客户端
│   └── futu_enrich.py                       # 富途增量同步、新鲜度门禁与 A+H 联合计算
├── tests/                                   # 全量离线单元测试（含 P0/P1 故障注入回归集）
├── docs/                                    # 架构设计图、ADR、三模型横评、执行计划与运行手册
└── legacy/                                  # 历史归档（2026-12 前免费多源爬虫与旧评级脚本）
```

详细目录职责见 [仓库目录说明](docs/architecture/repository-layout.md)。本地密钥（`.env`）、数据库（`*.db`、`var/`）、日志（`logs/`）与生成的每日报告（`reports/`）均被 `.gitignore` 严格隔离，严禁提交至 Git。

---

## 四、核心文档索引

- **架构与设计图**：[系统核心架构与设计图（5张 Mermaid 图）](docs/architecture/system-design.md)
- **分阶段开发计划**：[v2/v3 后续分阶段开发执行计划（M1–M4）](docs/plans/v2-execution-plan-2026-12.md)
- **三强模型横评与原报告归档**：[2026-12 强模型横评](docs/reviews/2026-12-model-benchmark/README.md)
- **战略共识与对照实验**：[2026-12-22 战略讨论纪要与双线对照实验规划](docs/plans/llm-advisor-roadmap-2026-12.md)
- **架构决策记录**：[ADR-0006：同花顺扶摇权威主源、物理隔离生产库与自包含投研底稿](docs/decisions/ADR-0006-fuyao-single-source-and-llm-dossier.md)
- **运行与验收手册**：[生产级双源数据管线运行与验收手册](docs/operations/fuyao-production-pipeline.md)
- **A/B 双轨个股提示词**：[prompts/stock_analysis_prompt.md](prompts/stock_analysis_prompt.md)
- **全部历史文档**：[docs/README.md](docs/README.md)

---

## 五、快速开始（生产主线）

```bash
# 1. 安装依赖（或按 pyproject.toml 分组安装）
pip install -r requirements.txt

# 2. 配置本地密钥（.env 已被 .gitignore 忽略，严禁提交）
cp .env.example .env

# 3. 检查双源 API 连通性
python3 fuyao_prod_sync.py --check
python3 fetch_futu.py --check

# 4. 同步生产库并原子发布当日投研底稿（自动校验目标交易日并更新 reports/prod/latest.json）
python3 fuyao_prod_sync.py --pool config/watch_pool.json --out-dir reports/prod

# 5. 离线复验指定历史日期（不消耗外部 API；可叠加 --no-futu 强制输出纯扶摇 v2）
python3 fuyao_prod_sync.py --validate-only --as-of 2026-12-23

# 6. 单股临时试跑（自动隔离输出至 reports/adhoc/，绝不覆盖正式全池日报）
python3 fuyao_prod_sync.py --codes 688825 --validate-only

# 7. 运行全量单元测试
python3 -m unittest discover -s tests -t . -q
```
