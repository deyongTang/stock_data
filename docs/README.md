# 项目文档中心

`docs/` 是本项目正式文档的唯一归档目录。根目录只保留 `README.md`、`AGENTS.md`、`CLAUDE.md` 等必须位于根目录的入口或代理说明。

## 文档分类

- `architecture/`：总体架构、数据模型、模块边界和目录规范
- `plans/`：项目计划、重构计划和阶段任务
- `operations/`：运行手册、定时任务、数据源和故障处理
- `research/`：因子定义、回测方法和模型评估口径
- `governance/`：角色分工、模型选型、成本和发布规则
- `decisions/`：重要架构决策记录（ADR）

## 当前文档

- [代码结构与仓库重组计划](plans/repository-reorganization.md)
- [项目总体计划](plans/project-plan.md)
- [P0-01：版本保护与数据库迁移框架](plans/tasks/P0-01-engineering-guardrails.md)
- [REF-001：建立Python包结构、文档目录与兼容入口](plans/tasks/REF-001-package-and-doc-layout.md)
- [P0-02：评级日期对齐与行情覆盖率门槛](plans/tasks/P0-02-as-of-date-and-coverage.md)
- [P0-02a：数据回填与 DDL 分离，补齐质量登记](plans/tasks/P0-02a-backfill-and-registry.md)
- [P0-03：单日行情派生值与字段组血缘](plans/tasks/P0-03-daily-quote-lineage.md)
- [数据库备份与迁移操作手册](operations/database-backup-and-migrations.md)
- [使用指南](operations/user-guide.md)
- [模型选型建议](governance/model-selection.md)
- [仓库目录说明](architecture/repository-layout.md)
- [ADR-0001：Python 包布局](decisions/ADR-0001-python-package-layout.md)
- [ADR-0002：评级日采用严格时间截面对齐](decisions/ADR-0002-point-in-time-rating-date.md)
- [ADR-0003：日线行情字段组血缘](decisions/ADR-0003-daily-quote-lineage.md)
- [REF-001 行为对比](architecture/ref-001-behavior-comparison.md)（基线已被 P0-02 作废）
- [P0-02 行为变更](architecture/p0-02-behavior-change.md)
- [研究文档说明](research/README.md)

## 维护规则

1. 新的正式文档必须放入 `docs/` 对应分类。
2. 每份文档写明状态、负责人和最后更新日期。
3. 架构或数据口径变更必须新增 ADR，不能只改代码。
4. 生成的报告、日志和数据库不属于文档，不得放入 `docs/`。
5. 移动或重命名文档时必须同步更新引用链接。
