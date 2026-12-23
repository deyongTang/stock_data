# 项目文档中心

`docs/` 是本项目正式文档的唯一归档目录。根目录只保留 `README.md`、`AGENTS.md`、`CLAUDE.md` 等必须位于根目录的入口或代理说明。

## 文档分类

- `architecture/`：总体架构、数据模型、模块边界和目录规范
- `plans/`：项目计划、重构计划和阶段任务
- `operations/`：运行手册、定时任务、数据源和故障处理
- `research/`：因子定义、回测方法和模型评估口径
- `governance/`：角色分工、模型选型、成本和发布规则
- `decisions/`：重要架构决策记录（ADR）
- `reviews/`：研发评审、架构拍板和交接记录

## 当前文档

### 当前生产主线（2026-12 同花顺扶摇单一权威源）

- [v2 后续分阶段开发执行计划（M1–M4）](plans/v2-execution-plan-2026-12.md)
- [系统核心架构与设计图（5张 Mermaid 图）](architecture/system-design.md)
- [仓库目录说明（2026-12 整理基线）](architecture/repository-layout.md)
- [2026-12-22 战略讨论纪要、核心共识与双线对照实验规划](plans/llm-advisor-roadmap-2026-12.md)
- [ADR-0006：同花顺扶摇单一权威源、物理隔离生产库与自包含投研底稿](decisions/ADR-0006-fuyao-single-source-and-llm-dossier.md)
- [同花顺扶摇生产级数据管线运行与验收手册](operations/fuyao-production-pipeline.md)
- [2026-12 强模型投研能力横评、三份原报告归档与底稿 v2 蓝图](reviews/2026-12-model-benchmark/README.md)
- [2026-12-22 强模型分析报告存档与底稿审查记录（GPT 6.3 Astra）](reviews/2026-12-22-gpt63-astra-analysis-and-audit.md)

### 历史演进与归档文档

- [项目北极星：大模型股票交易系统目标与实施路径](plans/llm-trading-north-star.md)
- [代码结构与仓库重组计划](plans/repository-reorganization.md)
- [项目总体计划](plans/project-plan.md)
- [P0-01：版本保护与数据库迁移框架](plans/tasks/P0-01-engineering-guardrails.md)
- [REF-001：建立Python包结构、文档目录与兼容入口](plans/tasks/REF-001-package-and-doc-layout.md)
- [P0-02：评级日期对齐与行情覆盖率门槛](plans/tasks/P0-02-as-of-date-and-coverage.md)
- [P0-02a：数据回填与 DDL 分离，补齐质量登记](plans/tasks/P0-02a-backfill-and-registry.md)
- [P0-03：单日行情派生值与字段组血缘](plans/tasks/P0-03-daily-quote-lineage.md)
- [P0-04：财务披露时间截面与不可变观察](plans/tasks/P0-04-financial-point-in-time.md)
- [P0-04R：研发接管、独立复验与生产发布候选](plans/tasks/P0-04R-independent-review-release-candidate.md)
- [P0-05A：LLM 评级协议、统一证据包与不可变存储](plans/tasks/P0-05A-llm-rating-contract-and-immutable-storage.md)
- [OPS-001：热门池每日运营闭环与评级日期安全](plans/tasks/OPS-001-hot-pool-daily-operations.md)
- [OPS-001 架构初验意见](reviews/OPS-001-架构初验意见.md)
- [OPS-001 架构验收结论](reviews/OPS-001-架构验收结论.md)
- [OPS-003 架构验收与调度启用记录](reviews/OPS-003-架构验收与调度启用记录.md)
- [P0-04 研发评审与架构拍板记录](reviews/P0-04-研发评审稿-v2.md)
- [P0-04 研发交付与生产副本验收](reviews/P0-04-研发交付与副本验收.md)
- [P0-04 架构验收结论](reviews/P0-04-架构验收结论.md)
- [P0-05A 架构独立验收结论](reviews/P0-05A-架构验收结论.md)
- [P0-05A 返修后架构独立验收结论](reviews/P0-05A-返修后架构验收结论.md)
- [P0-05A 生产发布记录](reviews/P0-05A-生产发布记录.md)
- [数据库备份与迁移操作手册](operations/database-backup-and-migrations.md)
- [热门池每日调度](operations/hot-pool-daily-scheduler.md)
- [Codex 大模型评级运行手册](operations/codex-rating-operations.md)
- [使用指南](operations/user-guide.md)
- [模型选型建议](governance/model-selection.md)
- [仓库目录说明](architecture/repository-layout.md)
- [ADR-0001：Python 包布局](decisions/ADR-0001-python-package-layout.md)
- [ADR-0002：评级日采用严格时间截面对齐](decisions/ADR-0002-point-in-time-rating-date.md)
- [ADR-0003：日线行情字段组血缘](decisions/ADR-0003-daily-quote-lineage.md)
- [ADR-0004：财务因子使用可观测时间截面](decisions/ADR-0004-financial-point-in-time.md)
- [ADR-0005：采用 LLM 主评级与交易结果反馈闭环](decisions/ADR-0005-llm-first-trading-feedback-loop.md)
- [REF-001 行为对比](architecture/ref-001-behavior-comparison.md)（基线已被 P0-02 作废）
- [P0-02 行为变更](architecture/p0-02-behavior-change.md)
- [研究文档说明](research/README.md)

## 维护规则

1. 新的正式文档必须放入 `docs/` 对应分类。
2. 每份文档写明状态、负责人和最后更新日期。
3. 架构或数据口径变更必须新增 ADR，不能只改代码。
4. 生成的报告、日志和数据库不属于文档，不得放入 `docs/`。
5. 移动或重命名文档时必须同步更新引用链接。
