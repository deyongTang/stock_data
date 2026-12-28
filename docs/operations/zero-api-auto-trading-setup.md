# 零 API Token 全自动模拟盘与红队复盘闭环部署指南（Google Apps Script 桥接）

本方案在 **0 大模型 API 费用、0 额外服务器** 的前提下，打通「AI 定时决策 → 自动落盘 `orders_inbox/order_YYYYMMDD.json` → 次日 09:25 前锁单 → 晚间 19:00 本地客观撮合 → 周六自动红队复盘沉淀 → 月末自动升级提案（人工拍板）」的无人值守闭环。

> 关联脚本：[bridge_orders_to_inbox.gs](../../deploy/gas/bridge_orders_to_inbox.gs)｜规则：[SKILL.md](../../prompts/SKILL.md)、[SKILL_ETF.md](../../prompts/SKILL_ETF.md)、[weekly_review_prompt.md](../../prompts/weekly_review_prompt.md)

---

## 一、每日 / 每周全自动时间线（北京时间 `Asia/Shanghai`）

| 时间 | 执行主体 | 动作 |
| :--- | :--- | :--- |
| **工作日 19:00** | Mac `launchd`（[`com.stockdata.fuyao-daily.plist`](../../deploy/launchd/com.stockdata.fuyao-daily.plist)） | 撮合昨日订单、刷新各账户 Excel 与排行榜，同步今日最新底稿至 Google Drive（周五额外生成客观 T+5 复盘底稿） |
| **工作日 / 每周五 21:00（`9:00 PM`）** | Gemini「已安排」/ ChatGPT Tasks | 直读 Drive `prompts/SKILL*.md` + 最新底稿与账户 `portfolio_latest.md`，输出带 `account_id` 的标准 JSON 并自动投递到 Drive 或 Gmail（Gemini 最多提前 1 小时预热，`9:00 PM` 严格避开 `19:00` 同步） |
| **21:15 / 22:00 / 次日 08:50** | **Google Apps Script 云端桥接器（免费）** | 通道 A/B/C 经 `LockService` 互斥与 `ALLOWED_SENDERS` 授权校验后，将 Google Doc / Gmail 订单转为纯文本 `order_YYYYMMDD.json` 写入 `orders_inbox/`（不覆盖已有文件）并写入 `cloud_receipts.json` 云端收据；通道 D 扫描原生 `.md`/Doc/Gmail 归档周六复盘报告（`redteam_latest.md` 单调更新 + 月度提案去重）；工作日 `08:30–09:20` 巡检日线缺单与底稿新鲜度并每日去重告警 |
| **次日 09:25 前** | Google Drive 云端收据锁定 | `cloud_receipts.json` 记录 `received_at` 与 `file_sha256` 绑定盘前时间；本地未同步到对应文件时触发单户 `waiting_for_sync` 暂停推进，防永久漏结算 |
| **次日 19:00** | Mac `launchd` | 校验 `cloud_receipts.json`、`account_id` 与 `track` 一致性后，按真实 OHLC、T+0/T+1、涨跌停、整手、费率客观结算，并原子输出 `paper_trading/release_manifest.json` |
| **每周六 08:00（`8:00 AM`）** | Gemini「已安排」（`weekly_review`） | 直读 `weekly_review_prompt.md` + `weekly_review_latest.md` + `leaderboard.md` + `redteam_lessons_ledger.md`，输出七节红队报告并自动归档；月末最后一个周六评估是否发送 `[模拟盘月度升级提案]` 邮件（人工拍板前绝不改写交易提示词） |

---

## 二、3 分钟一次性部署 Google Apps Script

1. 用持有 `stock_data_reports` 目录的 Google 账号打开 [script.google.com](https://script.google.com/) → 点击 **「新建项目」**，命名为 `deyong`（或 `stock-data-order-bridge`）。
2. 删除默认 `myFunction`，将仓库文件 [`deploy/gas/bridge_orders_to_inbox.gs`](../../deploy/gas/bridge_orders_to_inbox.gs) 的全部内容完整粘贴进去并保存（`Ctrl+S` / `Cmd+S`）。
3. 核对脚本顶部 `CONFIG`：
   - 若你的云盘存在多个同名 `stock_data_reports` 文件夹，请填入 **`ROOT_FOLDER_ID`**（打开 Drive 文件夹后 URL 末尾的那串 ID）；
   - 确认发件人白名单 **`ALLOWED_SENDERS`** / **`ADMIN_EMAILS`** / **`ALLOWED_REVIEW_SENDERS`** 与实际参与伙伴邮箱一致（未授权发件人或跨账户越权发单将被拒收告警）；
   - 如需将伙伴发件邮箱自动映射到账户（邮件标题和 JSON 都没写 `account_id` 时的兜底），在 **`SENDER_TO_ACCOUNT`** 中填入 `{"partner@example.com": "liuhongjing_daily"}`；
   - 默认告警收件人为当前登录 Google 账号，如需改发其他邮箱可填写 **`ADMIN_ALERT_EMAIL`**。
4. **先做一次只读演练**：顶部函数下拉框选择 **`dryRunPreview`** → 点击 **「运行」** → 首次按提示全选授权 Google Drive / Docs / Gmail / Mail 权限 → 确认底部「执行日志」显示 `"errors": []`（且包含 `"reviewsArchived"` 与 `"upgradeProposals"` 字段）。
5. **安装每日 3 次定时触发器**：顶部函数下拉框选择 **`setupDailyTriggers`** → 点击 **「运行」**。脚本会自动清理旧触发器，并注册北京时间 **`21:15`、`22:00`、`08:50`** 三个触发器。
   - **重要提示：不用点击右上角蓝色「部署（Deploy）」按钮**——「部署」仅用于发布公开 Web App；定时触发器只要顶部显示 **「已保存到云端硬盘」** 就会自动按最新代码执行。

> **安全与幂等保证**：桥接器使用 `LockService.getScriptLock()` 防止并发重入，使用 `PropertiesService` 按邮件消息 ID 幂等去重（逐封遍历线程、绝不漏单），校验 `ALLOWED_SENDERS` 与多处 `account_id`/`track` 冲突，并写入 `cloud_receipts.json` 锁定盘前时间与 SHA-256。它绝不覆盖 `orders_inbox/` 中已有相同 `as_of` 的有效纯文本订单（损坏占位文件则不会阻塞有效订单补投），也不会改动任何行情、Excel 或账本文件。后续代码更新只需覆盖粘贴并保存即可，无需重新授权（如调整了触发器时间则再运行一次 `setupDailyTriggers`）。

---

## 三、Gemini「已安排（Scheduled Actions）」开箱即用口令（推荐：直读 Drive，免传 Skill）

> 因为 Gemini 官方说明定时任务最多可能提前约 1 小时预热触发，且时间选择器只支持整点，晚间任务请统一设为 **`9:00 PM`**（确保严格晚于 `19:00` Mac 同步窗口）。直接让任务每次读取 Google Drive `stock_data_reports/prompts/` 下最新版文件，未来人工批准升级 `SKILL.md`（如 `v1.1 → v1.2`）时 **无需重配 Gemini 定时任务**。

### 1. `deyong_daily`（A 线日频个股｜每天或工作日 `9:00 PM`）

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

### 4. `weekly_review`（每周六红队自动复盘与月度升级提案｜每周六 `8:00 AM`）

```text
请先读取我 Google Drive 中 stock_data_reports/prompts/weekly_review_prompt.md 的全部审计规则，再读取 stock_data_reports/paper_trading/reviews/weekly_review_latest.md、stock_data_reports/paper_trading/leaderboard.md 和 stock_data_reports/paper_trading/reviews/redteam_lessons_ledger.md（若存在），严格按规则输出七节红队复盘报告（月末最后一个周六同步给出月度升级评估），并按第七节自动投递归档到 Drive 或发送 Gmail（主题 [REVIEW][YYYY-MM-DD]，若建议升级追加 [UPGRADE_PROPOSAL]）。严禁直接修改任何交易提示词。
```

---

## 四、合作伙伴接入（`liuhongjing_daily` / `xukai_daily`）

支持两种零人工干预方式，任选其一：

1. **Gemini + 共享 Google Drive**：伙伴安装最新版 `SKILL.md`，在「已安排」里把上方 `deyong_daily` 模板中的账户 ID 替换为 `liuhongjing_daily` / `xukai_daily` 即可（仅写纯 JSON 用 `order_YYYYMMDD.json`，完整 Markdown 报告必须用 `order_YYYYMMDD.md`）。若管理员只给伙伴开放 Excel 编辑权而未开放 `orders_inbox/` 写入权，伙伴改走方式 2。
2. **ChatGPT Tasks / 邮件转发（推荐默认）**：伙伴的 AI 定时任务使用 [`prompts/PROMPT_模拟盘通用提示词.md`](../../prompts/PROMPT_模拟盘通用提示词.md)，把输出邮件（或自动转发规则）发送到管理员 Gmail：
   - 推荐邮件标题严格为：`[ORDER][liuhongjing_daily][YYYY-MM-DD]`（或 `[ORDER][xukai_daily][YYYY-MM-DD]`）；
   - 或者在 `CONFIG.SENDER_TO_ACCOUNT` 与 `CONFIG.ALLOWED_SENDERS` 中绑定伙伴固定发件邮箱，只要邮件正文含 `as_of` 与 `decisions` 的 ```` ```json ```` 代码块即可自动校验授权并入箱。

---

## 五、常见问题与排查

| 现象 | 原因与处理 |
| :--- | :--- |
| **`paper_inbox_error` 出现 `account_id_mismatch` / `track_mismatch` / `receipt_sha_mismatch`** | 订单 JSON 的 `account_id`/`track` 与目录不符，或本地文件摘要与云端 `cloud_receipts.json` 不一致，后端引擎已主动拒收防串户与篡改。 |
| **`account_summaries` 出现 `waiting_for_sync`** | `cloud_receipts.json` 显示云端已收到某日订单但本地 `orders_inbox/` 尚未同步落盘，引擎仅暂停该受损账户推进 NAV，其余健康账户照常结算。 |
| **`accounts/<aid>/processed_gdocs/` 多了文件** | 正常现象：GAS 已成功把 Google Doc 转成纯文本 `order_YYYYMMDD.json` 并把原 Doc 移走归档，避免本地报 `unsupported_gdoc`。 |
| **`accounts/<aid>/failed_gdocs/` 出现文件** | 某份 Google Doc 缺少有效 ```` ```json ```` 块、日期非法、重复股票代码、价格/权重越界或 `account_id`/`track` 冲突，GAS 已将其隔离并发送告警邮件，修正后重投即可。 |
| **08:50 收到「盘前缺单提醒」或「底稿超期告警」邮件** | 当日 `dailyRequired` 账户在 08:30–09:20 窗口内仍未收到有效订单，或 `stock_analysis_report_latest.md` 超过 4 天未更新（每日自动去重发一次）。请排查对应任务并在 `09:25` 前补投。 |
| **平时没收到任何邮件** | 正常现象：全链路成功且无缺单时 GAS 完全静默，零打扰。 |
