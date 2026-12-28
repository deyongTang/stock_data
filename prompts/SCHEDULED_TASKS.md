# Gemini / ChatGPT 定时任务调度口令清单（全员开箱即用）

> **免传 Skill 极简模式**：无需在 Gemini 里单独上传/维护任何 Skill——下面的定时口令会让 AI 每次运行时**直接从 Google Drive `stock_data_reports/prompts/` 读取最新版规则**。以后管理员一旦升级规则版本（如 `v1.1 → v1.2`），所有人的定时任务次日自动无感生效。

---

## 首次配置（1 分钟，仅需做一次）

1. **添加云盘快捷方式**：打开 Google Drive → 左侧 **「与我共享」** → 找到 `stock_data_reports` → 右键 **「整理 → 添加快捷方式 → 我的云端硬盘」**（不做这步 Gemini 经常找不到共享目录）。
2. **开启关联应用权限**：在 Gemini **「设置 → 关联应用」** 打开 **Google Workspace（含 Google 云端硬盘与 Gmail）**。
3. **创建定时任务**：进入 Gemini **「已安排（Scheduled Actions）」**，按下方所属角色复制粘贴对应口令到 **「计划」** 框，选好频率与时间保存即可（Gemini 官方文档说明定时任务最多会提前约 1 小时预热触发，因此晚间统一设为 **`9:00 PM`**，确保绝对晚于 `19:00` Mac 数据同步窗口）。

---

## 一、管理员（德勇）4 个定时任务

### 1. `deyong_daily`（A 线日频个股｜每天 `9:00 PM`）

```text
请先读取我 Google Drive 中 stock_data_reports/prompts/SKILL.md 的全部规则，再严格按规则仅读取 stock_analysis_report_latest.md 和 paper_trading/accounts/deyong_daily/portfolio_latest.md（严禁读 archive/），为账户 deyong_daily（赛道 A_daily）生成交易指令，并在最后按规则第四节自动投递到 Drive 或 Gmail。
```

### 2. `deyong_weekly`（B 线周频个股｜每周五 `9:00 PM`）

```text
请先读取我 Google Drive 中 stock_data_reports/prompts/SKILL.md 的全部规则，再严格按规则仅读取 stock_analysis_report_latest.md 和 paper_trading/accounts/deyong_weekly/portfolio_latest.md（严禁读 archive/），为账户 deyong_weekly（赛道 B_weekly，horizon 填 1-4w）生成交易指令，并在最后按规则第四节自动投递到 Drive 或 Gmail。
```

### 3. `deyong_etf_weekly`（C 线跨资产 ETF｜每周五 `9:00 PM`）

```text
请先读取我 Google Drive 中 stock_data_reports/prompts/SKILL_ETF.md 的全部规则，再严格按规则仅读取 etf_allocation_report_latest.md 和 paper_trading/accounts/deyong_etf_weekly/portfolio_latest.md（严禁读 archive/），为账户 deyong_etf_weekly（赛道 C_etf_weekly）生成交易指令，并在最后按规则第四节自动投递到 Drive 或 Gmail。
```

### 4. `weekly_review`（全员周度红队复盘与月度升级提案｜每周六 `8:00 AM`）

> 此任务统一覆盖全部 5 个账户 + 3 条基准的横向对比，自动归档至 `paper_trading/reviews/redteam_latest.md`（全员共享可读）并幂等维护 `redteam_lessons_ledger.md`；月末最后一个周六额外评估是否发送 `[模拟盘月度升级提案]` 邮件给管理员拍板。

```text
请先读取我 Google Drive 中 stock_data_reports/prompts/weekly_review_prompt.md 的全部审计规则，再读取 stock_data_reports/paper_trading/reviews/weekly_review_latest.md、stock_data_reports/paper_trading/leaderboard.md 和 stock_data_reports/paper_trading/reviews/redteam_lessons_ledger.md（若存在），严格按规则输出七节红队复盘报告（月末最后一个周六同步给出月度升级评估），并按第七节自动投递归档到 Drive 或发送 Gmail（主题 [REVIEW][YYYY-MM-DD]，若建议升级追加 [UPGRADE_PROPOSAL]）。严禁直接修改任何交易提示词。
```

---

## 二、合作伙伴定时任务（每人仅需 1 个日线任务）

> 管理员每周六会统一产出涵盖全部 5 账户的红队周报并共享在 `paper_trading/reviews/redteam_latest.md`，伙伴无需重复创建会回写公共目录的复盘任务（避免互相覆盖）。

### 1. 刘红景 `liuhongjing_daily`（A 线日频个股｜每天 `9:00 PM`）

```text
请先读取我 Google Drive 中 stock_data_reports/prompts/SKILL.md 的全部规则，再严格按规则仅读取 stock_data_reports/stock_analysis_report_latest.md 和 stock_data_reports/paper_trading/accounts/liuhongjing_daily/portfolio_latest.md（严禁读取 archive/ 目录，严禁沿用往期旧价格），为账户 liuhongjing_daily（赛道 A_daily）生成明日交易指令。

完成后必须自动投递（二选一，优先方式 1）：
1. 优先写入 Google Drive 的 stock_data_reports/paper_trading/accounts/liuhongjing_daily/orders_inbox/：仅保存纯 JSON（不含 Markdown 正文）用 order_YYYYMMDD.json，保存完整 Markdown 报告（含文末唯一 ```json 代码块）必须用 order_YYYYMMDD.md（若只能创建 Google Doc，则命名为 ORDER_liuhongjing_daily_YYYYMMDD 放入该目录或 stock_data_reports 根目录，正文保留唯一一个 ```json 代码块）；
2. 若当前无 Drive 写入权限，请用 Gmail 发送邮件至 tangdeyong.com@gmail.com，主题严格为 [ORDER][liuhongjing_daily][YYYY-MM-DD]，正文保留唯一一个 ```json 代码块。
```

### 2. xukai `xukai_daily`（A 线日频个股｜每天 `9:00 PM`）

```text
请先读取我 Google Drive 中 stock_data_reports/prompts/SKILL.md 的全部规则，再严格按规则仅读取 stock_data_reports/stock_analysis_report_latest.md 和 stock_data_reports/paper_trading/accounts/xukai_daily/portfolio_latest.md（严禁读取 archive/ 目录，严禁沿用往期旧价格），为账户 xukai_daily（赛道 A_daily）生成明日交易指令。

完成后必须自动投递（二选一，优先方式 1）：
1. 优先写入 Google Drive 的 stock_data_reports/paper_trading/accounts/xukai_daily/orders_inbox/：仅保存纯 JSON（不含 Markdown 正文）用 order_YYYYMMDD.json，保存完整 Markdown 报告（含文末唯一 ```json 代码块）必须用 order_YYYYMMDD.md（若只能创建 Google Doc，则命名为 ORDER_xukai_daily_YYYYMMDD 放入该目录或 stock_data_reports 根目录，正文保留唯一一个 ```json 代码块）；
2. 若当前无 Drive 写入权限，请用 Gmail 发送邮件至 tangdeyong.com@gmail.com，主题严格为 [ORDER][xukai_daily][YYYY-MM-DD]，正文保留唯一一个 ```json 代码块。
```

---

## 三、可选：伙伴个人只读私享周复盘（每周六 `8:00 AM`）

如果某位伙伴希望单独针对自己独有的自选股看一份私享诊断（**纯只读，绝不往 Drive 写入文件覆盖公共台账**），可按需新建此任务（把 `<账户ID>` 替换为 `liuhongjing_daily` 或 `xukai_daily`）：

```text
请读取我 Google Drive 中 stock_data_reports/paper_trading/reviews/weekly_review_latest.md、stock_data_reports/paper_trading/leaderboard.md 和 stock_data_reports/paper_trading/accounts/<账户ID>/portfolio_latest.md，重点站在独立红队视角剖析我账户 <账户ID> 本周的收益、T+5 止损与踏空得失、以及与全员第一名/基准的差距，给出下周 3 条风控建议。仅在对话中输出供我阅读，不要往 Google Drive 写入任何文件，也不要修改任何提示词。
```

---

## 四、ChatGPT / 邮件转发兜底说明

如果伙伴使用 **ChatGPT Tasks** 或未绑定 Google Drive 写入插件：
- 在次交易日北京时间 **`08:50` 前**，将 AI 输出的完整内容（保留文末唯一一个含 `as_of` 与 `decisions` 的 ```` ```json ```` 代码块）发送或自动转发至 **`tangdeyong.com@gmail.com`**；
- 邮件标题严格填写为：**`[ORDER][<账户ID>][YYYY-MM-DD]`**（例如 `[ORDER][liuhongjing_daily][2026-12-28]`）；
- 管理员侧 Google Apps Script 云端桥接器会在 **`21:15 / 22:00 / 次日 08:50`** 自动校验发件人授权（`ALLOWED_SENDERS`）、归档进对应账户的 `orders_inbox/order_YYYYMMDD.json`、写入 `cloud_receipts.json` 云端收据，并按消息 ID 幂等防重。
