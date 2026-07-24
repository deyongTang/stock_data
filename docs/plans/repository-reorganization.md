# 代码结构与仓库重组计划

> 状态：总工程师批准，等待研发执行  
> 版本：v1.0  
> 日期：2026-07-24  
> 负责人：总工程师（设计与验收）/ 研发工程师（实施）

## 一、重组目标

当前项目以根目录脚本为主，抓取、数据库、评级、回测、报告和接口混放。项目规模继续扩大后，会出现导入关系混乱、入口重复、文档难找和修改影响面不清的问题。

本次重组只解决可维护性，不改变评级算法、数据口径或数据库内容。目标是：

1. 业务代码统一进入一个 Python 包。
2. 模块按能力划分，数据源、业务流程和接口边界清晰。
3. 文档集中归档并有统一索引。
4. 测试、配置、部署文件和运行数据各归其位。
5. 保留兼容入口，避免定时任务和 MCP 一次性中断。
6. 为后续时间截面、模型版本和回测修复提供稳定结构。

## 二、设计原则

- **不做微服务**：当前规模使用一个 Python 包和一个 SQLite 数据库足够。
- **不做大爆炸迁移**：先建立新结构，再逐个迁移；旧入口短期保留。
- **移动与改逻辑分开**：纯移动提交不得夹带算法或数据口径变化。
- **业务逻辑不放在脚本里**：CLI、定时任务和 MCP 只负责调用包内能力。
- **运行数据不进版本库**：数据库、日志、缓存和生成报告统一隔离。
- **目录深度适度**：通常不超过三层，不为单个函数建立复杂抽象。

## 三、目标目录

```text
stock_data/
├── README.md                    # 项目入口与快速开始
├── AGENTS.md                    # Codex 项目规则，必须留在根目录
├── CLAUDE.md                    # Claude 项目规则，必须留在根目录
├── pyproject.toml               # 依赖、命令入口、测试和格式化配置
├── src/
│   └── astock/
│       ├── __init__.py
│       ├── config.py            # 路径、阈值和环境配置
│       ├── cli.py               # 统一命令入口
│       ├── db/
│       │   ├── connection.py    # 连接和事务
│       │   ├── schema.py        # schema/迁移调用
│       │   └── queries.py       # 复用的数据库查询
│       ├── ingestion/
│       │   ├── sources/         # 腾讯、东财、新浪适配器
│       │   ├── daily_quotes.py
│       │   ├── financials.py
│       │   ├── news.py
│       │   └── enrichment.py
│       ├── rating/
│       │   ├── engine.py        # 因子与评分计算
│       │   ├── persistence.py   # 评级保存
│       │   └── config.py        # 模型版本和权重
│       ├── evaluation/
│       │   ├── performance.py
│       │   └── reports.py
│       ├── research/
│       │   ├── context.py       # LLM 上下文组装
│       │   └── packets.py       # 研究数据包
│       └── interfaces/
│           └── mcp.py           # MCP 工具定义
├── tests/
│   ├── unit/
│   ├── integration/
│   └── fixtures/
├── migrations/                  # 有序、可追踪的数据库迁移
├── config/
│   └── focus_pool.json
├── docs/
│   ├── README.md
│   ├── architecture/
│   ├── plans/
│   ├── operations/
│   ├── research/
│   ├── governance/
│   └── decisions/
├── deploy/
│   └── launchd/
├── var/                         # 全部忽略，不进入 Git
│   ├── data/
│   ├── logs/
│   └── reports/
└── compatibility wrappers       # 过渡期保留，稳定后删除
```

`db/queries.py` 只收纳确实被多处复用的查询，不为每张表机械创建 Repository 类。项目保持 Python 风格，避免照搬大型 Java 分层。

## 四、模块边界

### `ingestion`

负责从外部来源获取并规范化数据。`sources/` 只处理来源协议和字段映射；上层任务负责限流、重试、审计和写库。评级模块不得直接调用网络。

### `rating`

只读取已经落库且符合时间截面的数据，计算并保存版本化评级。不得负责抓数、生成网页或调用 LLM。

### `evaluation`

只评估已有评级和事后行情，负责 IC、分组组合、基准、成本和风险指标。不得修改生产权重。

### `research`

负责组装研究上下文和导出证据包。LLM 调用保持可选，定时数据任务不得依赖它。

### `interfaces`

MCP、CLI 和未来内部 API 都是薄入口，只做参数校验、权限边界和调用编排，不复制业务逻辑。

## 五、文档归档方案

| 当前文件 | 目标位置 |
|---|---|
| `PROJECT_PLAN.md` | `docs/plans/project-plan.md` |
| `使用指南.md` | `docs/operations/user-guide.md` |
| `模型选型建议.md` | `docs/governance/model-selection.md` |
| README 中的数据源限制 | `docs/operations/data-sources.md`，README 保留摘要 |
| schema 和模块说明 | `docs/architecture/data-model.md` |
| 评级与回测口径 | `docs/research/methodology.md` |

根目录 `README.md` 只保留项目简介、安装、三个最常用命令和文档入口。生成的策略报告迁入 `var/reports/`，不与正式方法文档混放。

重要决策使用 ADR：

```text
docs/decisions/
├── ADR-0001-python-package-layout.md
├── ADR-0002-point-in-time-data.md
└── ADR-0003-versioned-ratings.md
```

## 六、统一命令入口

目标命令形式：

```bash
astock db init
astock data update --date 20260724
astock pool refresh
astock rating run
astock evaluation update
astock report strategy
astock mcp serve
```

过渡期内，`daily_update.py`、`focus_pool.py`、`rate_stocks.py` 和 `mcp_server.py` 保留为薄包装器，只导入并调用 `astock` 包。待 launchd、MCP 配置和使用文档全部切换并稳定运行至少一周后，再删除兼容入口。

## 七、迁移顺序

### R0：版本保护（依赖 P0-01）

- 建立 Git 基线、`.gitignore`、数据库备份和迁移框架。
- 记录所有现有命令、输出文件和定时任务路径。
- 不移动文件，不修改业务行为。

**工期**：2–3天，与总体计划 P0-01 合并执行。

### R1：文档与包骨架

- 建立 `docs/` 索引和分类。
- 迁移根目录正式文档并修复全部链接。
- 新建 `pyproject.toml`、`src/astock/` 和 `tests/`。
- 配置 `pytest` 与 Ruff；暂不强制全量类型检查。

**工期**：2–3天。

### R2：核心模块移动

- 先移动数据库连接、评级和评估模块。
- 根目录入口改成兼容包装器。
- 只调整导入路径，不改变 SQL、评分公式或输出。
- 用固定数据库副本比较迁移前后的结果。

**工期**：2–4天。

完成 R2 后，总体计划 P0-02 和 P0-05 直接在新包结构中实现，避免重复搬迁。

### R3：数据采集模块移动

- 在执行 P0-03 时，将腾讯、东财和新浪代码拆分到 `ingestion/sources/`。
- 抽取公共限流、错误记录和数据来源元数据。
- 保留现有重点池和全市场限制。

**工期**：与 P0-03 合并，额外增加1–2天。

### R4：入口和部署切换

- 切换 launchd 到统一 CLI。
- 切换 MCP 启动入口。
- 更新 README、操作手册和故障恢复步骤。
- 连续观察至少5个工作日。

**工期**：2–3天，加5个工作日观察。

### R5：运行数据整理与清理

- 在备份验证后，将数据库、日志和报告迁入 `var/`。
- 配置路径兼容旧数据库位置，禁止静默创建空库。
- 删除已经无调用方的兼容包装器和重复说明。

**工期**：2–3天。

## 八、首个研发任务：REF-001

**名称**：建立包结构、文档目录与兼容入口  
**依赖**：P0-01 完成并通过 G0  
**建议模型**：GPT-5.6 Terra `medium`；导入路径或启动问题可升至 `high`  
**计划工期**：4–7个工作日  

### 工作范围

- 执行 R1 和 R2。
- 不迁移数据库文件。
- 不修改 schema、评分公式、权重和抓取逻辑。
- 不删除现有命令入口。

### 必须提交

- `pyproject.toml` 和可安装的 `astock` 包；
- 文档索引与迁移映射；
- 最小单元/集成测试；
- 根目录兼容包装器；
- 迁移前后行为对比记录；
- 回滚说明。

### 验收标准

1. `pytest` 全部通过，单元测试不访问外网。
2. 从任意工作目录启动时，数据库和 schema 路径仍正确。
3. 原有四个主要入口仍能显示帮助或执行等价流程。
4. MCP 工具名称和参数保持不变。
5. 固定数据库副本上，迁移前后的评级结果逐行一致。
6. launchd 在 R4 前保持原路径，不因本任务中断。
7. 根目录不再新增业务实现文件。

## 九、完成标准

仓库重组只有同时满足以下条件才算完成：

- 正式 Python 代码全部位于 `src/astock/`；
- 根目录只保留项目入口、治理文件和临时兼容包装器；
- 所有正式文档可从 `docs/README.md` 找到；
- 运行数据全部被 Git 忽略；
- 单元测试不依赖真实网络或生产数据库；
- 数据抓取、评级、评估、研究和接口之间不存在反向依赖；
- launchd、CLI 和 MCP 连续稳定运行；
- 兼容包装器删除前经过总工程师批准。

## 十、总工程师决策

1. 批准目标目录和模块边界。
2. 禁止一次性大规模移动并同时修改业务逻辑。
3. P0-01 优先完成；随后执行 REF-001，再继续评级正确性修复。
4. 不为追求“架构漂亮”引入微服务、容器编排或复杂 ORM。
5. 重构评价标准是维护成本下降且行为不变，不是目录数量增加。
