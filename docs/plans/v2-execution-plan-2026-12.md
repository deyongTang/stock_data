# v2/v3 后续分阶段开发执行计划（M1–M4）

- **状态**：已排期（M0 与双源底稿 v3 已完成，待推进 Opus 审查与多轨实证）
- **负责人**：项目负责人（决策）、总工程师 Antigravity（架构与验收）、研发子代理 `Gemini Helium (High)`（编码与单测）
- **最后更新**：2026-12-23
- **关联基线**：`277f5f6`（GitHub `main`，富途接入 + v3 双源底稿 + A/B 双轨提示词已完成本地验收待提交）
- **关联文档**：
  - [2026-12 强模型投研能力横评、三份原报告归档与底稿 v2 蓝图](../reviews/2026-12-model-benchmark/README.md)
  - [2026-12-22 战略讨论纪要、核心共识与双线对照实验规划](llm-advisor-roadmap-2026-12.md)
  - [强模型投研提示词索引与 A/B 双轨提示词](../../prompts/stock_analysis_prompt.md)
  - [系统核心架构与设计图](../architecture/system-design.md)
  - [ADR-0006：同花顺扶摇单一权威源、物理隔离生产库与自包含投研底稿](../decisions/ADR-0006-fuyao-single-source-and-llm-dossier.md)
  - [同花顺扶摇生产级数据管线运行与验收手册](../operations/fuyao-production-pipeline.md)

---

## 一、项目目标与开发纪律（铁律）

### 1. 纯粹目标
围绕一条最干净、最低成本、可验证的链路持续收口：

> **同花顺扶摇主源 + 富途 OpenAPI 增量补充底稿（v3） → 三轨独立强模型交易顾问（A 线日频操作 / B 线周频个股 / C 线周频 ETF） → JSON 决策账本客观成绩单实证**

### 2. 工程纪律
1. **宁缺毋滥，绝不喂脏数据**：上游 `null` 严格保留为 `NULL` / `—`，严禁静默补零；富途 `0`-as-missing 占位值统一规范为 `None`；富途 A 股股息字段已禁用，绝不覆盖扶摇；上游已知口径陷阱（如 Q1/Q3 扣非 ROE 沿用旧值）必须在入库与渲染双层拦截并透明表注。
2. **确定性脚本与强模型彻底解耦**：本地管线 **100% 确定性 Python 实现（零本地大模型调用、零主观打分）**，只负责把事实与纯数学派生指标备齐。
3. **研发分工清晰**：总工程师负责架构、规范、Review 与独立验收；所有代码、SQL 与单元测试编写统一委派 `rd-engineer`（`Gemini Helium (High)`）执行。
4. **严守克制与安全边界**：不搞过度设计；未经用户明确指令不执行 Git commit / push；绝不触碰历史混杂库 `a_stock.db`；严禁在代码、日志或文档中泄露 `.env` 凭据。

---

## 二、已完成基线（M0 + v3 双源升级，截至 2026-12-23）

- [x] **单一权威源与物理隔离生产库**：建成 `var/fuyao_prod.db`（14 张扶摇洁净主表，`schema_fuyao.sql`）与 fail-closed `validate_prod_snapshot` 强校验门禁，彻底隔离 `a_stock.db`。
- [x] **机构级底稿 v2（`fuyao-prod-brief-v2`）上线验收**：
  - 新增「二、监控池组合风险与相关性矩阵」（20/60 日波动率、两两皮尔逊相关系数与 `>= 0.70` 高相关警告）；
  - 接入 `/api/a-share/auction/snapshot` 原生流通市值、推算换手率与低流通盘解禁预警；
  - 新增「单季度财务拆分表（近 4 个可算单季）」与归母占比骤降利润归属提示；
  - 累计财报表补齐合并净利、归母占比、扣非 ROE、合并净现比、自由现金流余额，`分红支付` 更名为 `分红及付息支付`；
  - 上年同期亏损同比纠偏为 `扭亏为盈`，比较期/招股期披露日显式标注；
  - 补齐近 3 年年度除息汇总与上一完整财年估算分红率；
  - 捕获并双保险拦截扶摇 Q1/Q3 `index_deduct_weighted_avg_roe` 静默沿用上期值的脏数据陷阱，清理库内 12 条脏值；
  - 公告摘要显式标注历史时点边界。
- [x] **双源互补底稿 v3（`fuyao-futu-prod-brief-v3`，本地已验收待提交）**：
  - 接入富途 OpenAPI（`Ed25519` AppKey 只读签名客户端 `src/astock/sources/futu.py`），追加 5 张物理隔离表 `futu_*`（快照/主力资金流/筹码分布/卖方一致预期/沪深港通南向）；
  - 补齐原生总股本/流通股本/流通占比/日换手率、1/5/20 日主力资金流与分档、筹码分布及日环比 `profit_ratio_delta_pct`、卖方一致预期与隐含空间；
  - 补齐中芯国际 `688981` / `HK.00981` A/H 溢价率、A+H 联合总市值与联合 PE-TTM、南向资金通道口径（附滞后说明）；
  - 补齐海外同行映射（`US.MU` / `US.NVDA`）与汇率快照（`FX.HKDCNH` / `FX.USDCNH`）；
  - 新增顶部确定性「〇、今日边际变化速览」与客观事件标签（支持 A 线日频聚焦）；
  - 富途任何异常均优雅降级，绝不阻断扶摇主流程与原子发布（`--skip-futu` 可显式关闭）。
- [x] **A / B 双轨强模型提示词（本地已落盘待提交）**：
  - [stock_analysis_daily_prompt.md](../../prompts/stock_analysis_daily_prompt.md)（A 线：日频盯盘 → 明日可执行操作单 + 深度分析 + `A_daily` JSON 决策记录）；
  - [stock_analysis_weekly_prompt.md](../../prompts/stock_analysis_weekly_prompt.md)（B 线：周频趋势 → 未来 1–4 周配置单 + 深度基本面研报 + `B_weekly` JSON 决策记录）。
- [x] **Mac 原生定时调度正式上线**：安装并启用 `com.stockdata.fuyao-daily`（工作日 `19:00 Asia/Shanghai`），接通 `/api/a-share/calendar/trading-days` 非交易日自动跳过，卸载清理两个失效旧任务。
- [x] **三强模型横评与资产归档**：归档 `GPT 6.3 Astra` / `Gemini Neon` / `Claude Opus 5.5` 三份原始 PDF 报告与结论。
- [x] **富途 `dev` AppKey 到期提醒**：当前 `dev` AppKey 将于 **`2027/01/22`** 过期，需提前续期。

---

## 三、后续分阶段开发计划（M1–M4）

### M1：Opus 5.5 全仓审查整改与底稿 v2 封版

| 维度 | 说明 |
| :--- | :--- |
| **核心目标** | 借力 Opus 5.5 的金融口径与风控眼光对当前生产主线做一次独立总检，修复真问题后将底稿 v2 正式封版。 |
| **具体任务** | 1. 将已备好的只读审查提示词提交给 Opus 5.5，覆盖主线文档、代码、测试与 `stock_analysis_report_20261223.{md,json}`；<br>2. 由总工程师逐条甄别审查意见，仅落地确凿的 **P0 / P1** 问题（拒绝过度设计）；<br>3. 同步更新 [fuyao-production-pipeline.md](../operations/fuyao-production-pipeline.md) 与 [system-design.md](../architecture/system-design.md) 至 v2 口径（补齐 `float_market_cap`、`roe_deduct_weighted`、相关性矩阵、单季拆分、交易日历跳过等说明）；<br>4. 补齐对应回归单元测试。 |
| **验收标准** | 全量 `unittest discover` 100% PASS；`fuyao_prod_sync.py --validate-only` 输出 `[gate=PASS]`；文档与代码完全一致，底稿 v2 字段**正式封版**（后续观察期不再随意变动口径）。 |

---

### M2：个股池定型、停牌隔离门禁与云盘自动同步

| 维度 | 说明 |
| :--- | :--- |
| **核心目标** | 补齐扩池所需的门禁容错，并打通 Mac → 云盘 → 手机/网页端直读最后一公里，彻底解放人工拷贝。 |
| **具体任务** | 1. 敲定实验组 A（个股线）最终监控池：维持 3 只核心股，或补同行对照组扩至 **6–8 只**（更新 `config/watch_pool.json`）；<br>2. 升级 `validate_prod_snapshot` 与 `build_prod_brief`，实现 **单股停牌隔离机制**：池内某只股票临时停牌时标记 `suspended` 并在报告中单列提示，**不连坐阻断**其余正常交易股票的门禁发布；<br>3. 在 `deploy/launchd/run_fuyao_daily.zsh` 中增加可选云盘同步目录拷贝（通过环境变量/配置文件指定本机 Google Drive 或 OneDrive 同步目录，零云盘 API OAuth 运维）。 |
| **验收标准** | 新增「单股停牌不连坐 + 全员异常仍熔断」离线单元测试全绿；工作日 `19:00` 调度自动完成同步并落地云盘目录，手机/网页端 Gemini 或 Claude 实测可直读最新 `stock_analysis_report_YYYYMMDD.md`。 |

---

### M3：实验组 C —— ETF 中长线配置线（周频对照实验）

| 维度 | 说明 |
| :--- | :--- |
| **核心目标** | 与个股 A 线（日频盯盘）/ B 线（周频趋势）物理隔离，落地面向中长线趋势与攻守轮动的周频 ETF 配置底稿，构成「A / B / C 三轨对照实验」。 |
| **具体任务** | 1. 实测同花顺扶摇原生 `/api/fund/*` 接口返回字段与边界：`/api/fund/market`、`/api/fund/performance`、`/api/fund/portfolio`、`/api/fund/corporate-actions/dividends`、`/api/fund/diagnostics/detail`、`/api/fund/quota`（QDII 额度溢价预警）、`/api/fund/news`；<br>2. 新增独立配置 `config/etf_pool.json`（推荐初始 7–8 只攻守平衡标的：沪深300 `510300.SH`、红利低波 `512890.SH`、科创50 `588000.SH`、半导体 `512480.SH`、恒生科技 `513180.SH`、纳指 `513100.SH`、黄金 `518880.SH`、国债 `511010.SH`/`511090.SH`）；<br>3. 新增独立表结构（或独立库 `var/fuyao_etf.db`）与 `etf_prod_sync.py`；报告包含 20/60/120/250 日动量、MA60/120/250 趋势、最大回撤、波动率与相关性矩阵、重仓行业分布及 QDII 额度提示；<br>4. 配置独立周频 `launchd` 调度（每周五 `19:10 Asia/Shanghai`，含交易日历判断），原子发布 `reports/prod/etf_allocation_report_YYYYMMDD.{md,json}`；<br>5. 沉淀专属精简强模型提示词 `prompts/etf_allocation_prompt.md`。 |
| **验收标准** | 与个股线代码/配置/库/报告完全物理隔离；核心计算与门禁离线单元测试全绿；周五盘后实盘 `[gate=PASS]` 生成首份 ETF 配置底稿，并经至少 1 个顶级强模型实测验收。 |

---

### M4：极简客观成绩单与 1–3 个月三轨实证对照期

| 维度 | 说明 |
| :--- | :--- |
| **核心目标** | 用不可篡改的客观收益与回撤数据说话，彻底回答「每天看盘做波段（A 线）、每周复盘做趋势（B 线）、还是 ETF 长线配置（C 线）更赚钱」。 |
| **具体任务** | 1. 建立极简、只追加不篡改的决策记录表（`var/decision_ledger.db` 或结构化 JSONL）：直接解析 A / B / C 三套提示词文末产出的标准 `json` 决策块（字段：`as_of`、`track`、`model`、`decisions[].{code, action, trigger_price_low, trigger_price_high, take_profit_price, stop_loss_price, target_weight_pct, horizon, confidence, thesis}`）；<br>2. 编写轻量确定性 Python 核算脚本：按真实 A 股/ETF 规则（扣佣金与印花税、T+1、真实可成交价位触发校验）统计各轨累计收益、最大回撤、胜率与换手摩擦成本；<br>3. 固定对照两条静态基准：**沪深 300 静态持有**、**50% 沪深 300 + 50% 黄金/国债静态平衡**；<br>4. 连续运行满 **12 周（约 60 个交易日）** 后，输出实证总评报告，并按「四步归因法」复盘：**1. 数据盲区 → 2. 换强模型 → 3. 资产匹配度 → 4. 进出节奏**。 |
| **验收标准** | 形成连续可审计的 12 周三轨净值与回撤对照表；据此做出明确商业/个人使用决策（保留胜出路线、继续优化数据，或理性止损将其定位于纯排雷与投研效率工具）。 |

---

## 四、明确不做清单（反过度设计护栏）

1. **实证跑通前不重资产投入**：不购买云服务器、不运维云数据库、不在公网暴露带鉴权的 MCP 服务。
2. **不开发自动实盘下单接口**：系统定位为「权威事实底座 + 强模型交易顾问」，最终买卖决策权由人掌控。
3. **不回退混用历史包袱**：不向 `a_stock.db` 追加数据、不重新引入免费公开爬虫、不编写本地主观规则打分模型。
4. **严守合规红线**：无投顾牌照前不对外承诺收益、不收费输出个股荐股指令。
