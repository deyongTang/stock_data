# A 股权威事实底座与大模型投研辅助系统（stock_data）

面向严肃个人投研的 **A 股确定性数据管线与大模型分析底稿系统**。  
当前生产主线以 **同花顺扶摇官方金融 API** 作为单一权威数据源，经物理隔离生产库（`var/fuyao_prod.db`）与 fail-closed 质量门禁，每日盘后生成零脏数据、纯事实的日期化分析底稿（`stock_analysis_report_YYYYMMDD.{md,json}`），交由顶级强模型（Gemini / ChatGPT / Claude）充当交易顾问辅助决策。

> **核心原则**：宁缺毋滥，绝不喂脏数据。本地管线 **100% 确定性 Python 实现（零本地大模型调用、零主观打分）**，只负责把事实与纯数学指标准备干净；综合推理、联网宏观补充与风险提示交由强模型完成。系统不承诺收益，先通过客观记录验证效果。

---

## 一、核心架构总览

```mermaid
flowchart LR
    API["同花顺扶摇 API (单一权威源)"] --> SYNC["fuyao_prod_sync.py (确定性 Python)"]
    SYNC --> DB[("var/fuyao_prod.db (14张纯扶摇表)")]
    DB --> GATE{"Fail-Closed 质量门禁"}
    GATE -->|"PASS (原子发布)"| REPORT["stock_analysis_report_YYYYMMDD.md / .json"]
    GATE -->|"FAIL (熔断)"| KEEP["拒绝发布, 保留既有报告"]
    REPORT --> CLOUD["云盘同步 (Google Drive / OneDrive)"]
    PROMPT["prompts/stock_analysis_prompt.md"] --> LLM["强模型 (Gemini / GPT / Claude)"]
    CLOUD --> LLM
    WEB["联网补充 (宏观 / 行业现货 / 海外映射)"] --> LLM
    LLM --> USER["决策参考与客观成绩单复盘"]
```

完整 5 张核心设计图（系统闭环、每日门禁时序、14 张生产表 ER 图、个股 vs ETF 双线对照实验架构、新旧代码隔离边界）见：**[系统核心架构与设计图](docs/architecture/system-design.md)**。

---

## 二、清晰目录结构

仓库已完成根目录收口，所有 2026-12 前的早期免费爬虫与旧 Codex 评级脚本已归档至 `legacy/`，根目录仅保留当前生产主线入口：

```text
stock_data/
├── README.md                              # 项目总览与快速入口
├── .env.example                           # 同花顺扶摇 API Key 配置模板
├── fuyao_prod_sync.py                     # 【核心入口】生产库同步 + 门禁校验 + 报告原子发布
├── fetch_fuyao.py                         # 【调试工具】扶摇 API 连通性检查与单点拉取
├── mcp_server.py                          # 【可选副入口】本地只读 MCP 服务
├── schema_fuyao.sql                       # 【生产库表】14 张纯扶摇隔离表结构
├── config/
│   └── watch_pool.json                    # 生产监控标的池与宽基基准清单
├── prompts/
│   └── stock_analysis_prompt.md           # 跨模型精简提示词 (锁死底线, 放开大脑)
├── deploy/launchd/
│   ├── com.stockdata.fuyao-daily.plist    # macOS launchd 每日盘后定时调度模板
│   └── run_fuyao_daily.zsh                # 带防重入文件锁的执行包装脚本
├── src/astock/sources/
│   ├── fuyao.py                           # 扶摇官方 API 基础客户端
│   └── fuyao_prod.py                      # 生产同步、强校验门禁与报告渲染核心逻辑
├── tests/                                 # 全量自动化测试 (199/199 PASS)
├── docs/                                  # 架构设计图、ADR、战略规划与运行手册
└── legacy/                                # 历史归档 (2026-12前免费多源爬虫与旧评级脚本)
```

详细目录职责见 [仓库目录说明](docs/architecture/repository-layout.md)。本地密钥（`.env`）、数据库（`*.db`、`var/`）、日志（`logs/`）与生成的每日报告（`reports/`）均被 `.gitignore` 严格隔离，不会提交至 Git。

---

## 三、核心文档索引

- **架构与设计图**：[系统核心架构与设计图（5张 Mermaid 图）](docs/architecture/system-design.md)
- **战略共识与双线实验**：[2026-12-22 战略讨论纪要、核心共识与双线对照实验规划](docs/plans/llm-advisor-roadmap-2026-12.md)
- **架构决策记录**：[ADR-0006：同花顺扶摇单一权威源、物理隔离生产库与自包含投研底稿](docs/decisions/ADR-0006-fuyao-single-source-and-llm-dossier.md)
- **运行与验收手册**：[同花顺扶摇生产级数据管线运行与验收手册](docs/operations/fuyao-production-pipeline.md)
- **强模型提示词**：[prompts/stock_analysis_prompt.md](prompts/stock_analysis_prompt.md)
- **全部历史文档**：[docs/README.md](docs/README.md)

---

## 四、快速开始（生产主线）

```bash
# 1. 安装依赖
pip install -r requirements.txt

# 2. 配置本地同花顺扶摇 API Key（.env 已被 .gitignore 忽略，严禁提交）
cp .env.example .env

# 3. 检查接口连通性
python3 fetch_fuyao.py --check

# 4. 同步生产库并原子发布当日投研底稿
python3 fuyao_prod_sync.py --pool config/watch_pool.json --out-dir reports/prod

# 5. 仅离线复验门禁并重新导出报告（不消耗外部 API）
python3 fuyao_prod_sync.py --validate-only

# 6. 运行全量单元测试
python3 -m unittest discover -s tests -t . -q
```
