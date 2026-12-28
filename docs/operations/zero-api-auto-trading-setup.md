# 零 API Token 全自动模拟盘闭环部署指南（Google Apps Script 桥接）

本方案在 **0 大模型 API 费用、0 额外服务器** 的前提下，打通「AI 定时决策 → 自动落盘 `orders_inbox/order_YYYYMMDD.json` → 次日 09:25 前锁单 → 晚间 19:00 本地客观撮合」的无人值守闭环。

> 关联脚本：[bridge_orders_to_inbox.gs](../../deploy/gas/bridge_orders_to_inbox.gs)｜Skill：[SKILL.md](../../prompts/SKILL.md)、[SKILL_ETF.md](../../prompts/SKILL_ETF.md)

---

## 一、每日全自动时间线（北京时间 `Asia/Shanghai`）

| 时间 | 执行主体 | 动作 |
| :--- | :--- | :--- |
| **工作日 19:00** | Mac `launchd`（[`com.stockdata.fuyao-daily.plist`](../../deploy/launchd/com.stockdata.fuyao-daily.plist)） | 撮合昨日订单、刷新各账户 Excel 与排行榜，同步今日最新 `stock_analysis_report_latest.md` / `etf_allocation_report_latest.md` 至 Google Drive |
| **工作日 19:30 / 周五 19:35 / 19:40** | Gemini「已安排」/ ChatGPT Tasks | 读取最新底稿与本账户 `portfolio_latest.md`，输出带 `account_id` 的标准 JSON，并投递到 Drive（纯 `.json` 或 Google Doc）或 Gmail |
| **20:00 / 21:30 / 次日 08:50** | **Google Apps Script 云端桥接器（免费）** | 扫描 Drive 与 Gmail，校验并转换为纯文本 `order_YYYYMMDD.json` 写入对应账户 `orders_inbox/`，归档原 Google Doc / 打标已处理邮件；08:50 顺带巡检日线账户是否缺单 |
| **次日 09:25 前** | Google Drive 云端时间戳锁定 | 文件落盘时间锁定在盘前，Mac 夜间休眠不影响次日 19:00 的 `submitted_at <= 09:25` 截单审计 |
| **次日 19:00** | Mac `launchd` | 读取 `orders_inbox/order_YYYYMMDD.json`，按真实 OHLC、T+1、涨跌停、整手、费率客观结算 |

---

## 二、3 分钟一次性部署 Google Apps Script

1. 用持有 `stock_data_reports` 目录的 Google 账号打开 [script.google.com](https://script.google.com/) → 点击 **「新建项目」**，命名为 `stock-data-order-bridge`。
2. 删除默认 `myFunction`，将仓库文件 [`deploy/gas/bridge_orders_to_inbox.gs`](../../deploy/gas/bridge_orders_to_inbox.gs) 的全部内容完整粘贴进去并保存（`Ctrl+S` / `Cmd+S`）。
3. 核对脚本顶部 `CONFIG`：
   - 若你的云盘存在多个同名 `stock_data_reports` 文件夹，请填入 **`ROOT_FOLDER_ID`**（打开 Drive 文件夹后 URL 末尾的那串 ID）；
   - 如需将伙伴发件邮箱自动映射到账户（邮件标题和 JSON 都没写 `account_id` 时的兜底），在 **`SENDER_TO_ACCOUNT`** 中填入 `{"partner@example.com": "liuhongjing_daily"}`；
   - 默认告警收件人为当前登录 Google 账号，如需改发其他邮箱可填写 **`ADMIN_ALERT_EMAIL`**。
4. **先做一次只读演练**：顶部函数下拉框选择 **`dryRunPreview`** → 点击 **「运行」** → 首次按提示完成 Google Drive / Docs / Gmail / Mail 授权（若出现未验证应用提示，点「高级 → 转至项目（不安全）」继续，这是你自己的私有脚本）→ 查看底部「执行日志」确认能定位到全部 5 个账户目录。
5. **安装每日 3 次定时触发器**：顶部函数下拉框选择 **`setupDailyTriggers`** → 点击 **「运行」**。脚本会自动清理旧触发器，并注册北京时间 **`20:00`、`21:30`、`08:50`** 三个触发器。

> **安全与幂等保证**：桥接器绝不覆盖 `orders_inbox/` 中已有相同 `as_of` 的纯文本订单文件（保护 `mtime`、防止 `conflicting_orders`），也不会改动任何行情、Excel 或账本文件。

---

## 三、Gemini「已安排（Scheduled Actions）」开箱即用口令

> 记得先在 Gemini 网页版「Skill」中重新上传最新版的 [`prompts/SKILL.md`](../../prompts/SKILL.md) 与 [`prompts/SKILL_ETF.md`](../../prompts/SKILL_ETF.md)（版本 `v1.1`）。

### 1. `deyong_daily`（A 线日频个股｜每周一至周五 `19:30`）

```text
请调用 a-share-paper-trader skill，仅读取 Google Drive 中 stock_data_reports 目录下的以下两份最新文件：
1. stock_analysis_report_latest.md
2. paper_trading/accounts/deyong_daily/portfolio_latest.md

严禁读取 archive/ 目录下的任何历史归档，严禁沿用往期轮次旧价格。
JSON 中必须包含 "account_id": "deyong_daily" 与 "track": "A_daily"，as_of 填今日底稿数据交易日。
完成后必须按 Skill 第四节自动投递：优先保存至 stock_data_reports/paper_trading/accounts/deyong_daily/orders_inbox/order_YYYYMMDD.json（若只能新建 Google Doc 则命名为 ORDER_deyong_daily_YYYYMMDD 放入 orders_inbox/ 或根目录）；若无 Drive 写入权限，请用 Gmail 发送主题为 [ORDER][deyong_daily][YYYY-MM-DD] 的邮件给我自己，正文保留唯一一个 ```json 代码块。
```

### 2. `deyong_weekly`（B 线周频个股｜每周五 `19:35`）

```text
请调用 a-share-paper-trader skill，仅读取 Google Drive 中 stock_data_reports 目录下的以下两份最新文件：
1. stock_analysis_report_latest.md
2. paper_trading/accounts/deyong_weekly/portfolio_latest.md

严禁读取 archive/ 目录下的任何历史归档，严禁沿用往期轮次旧价格。
JSON 中必须包含 "account_id": "deyong_weekly" 与 "track": "B_weekly"，horizon 填 "1-4w"，as_of 填最新底稿数据交易日。
完成后必须按 Skill 第四节自动投递：优先保存至 stock_data_reports/paper_trading/accounts/deyong_weekly/orders_inbox/order_YYYYMMDD.json（若只能新建 Google Doc 则命名为 ORDER_deyong_weekly_YYYYMMDD）；若无 Drive 写入权限，请用 Gmail 发送主题为 [ORDER][deyong_weekly][YYYY-MM-DD] 的邮件给我自己，正文保留唯一一个 ```json 代码块。
```

### 3. `deyong_etf_weekly`（C 线跨资产 ETF｜每周五 `19:40`）

```text
请调用 etf-asset-allocator skill，仅读取 Google Drive 中 stock_data_reports 目录下的以下两份最新文件：
1. etf_allocation_report_latest.md
2. paper_trading/accounts/deyong_etf_weekly/portfolio_latest.md

严禁读取 archive/ 目录下的任何历史归档，严禁沿用往期轮次旧价格或溢价率。
重点核查 QDII 场内折溢价率（溢价 >= 5% 严禁新开仓）。JSON 中必须包含 "account_id": "deyong_etf_weekly" 与 "track": "C_etf_weekly"，as_of 填最新 ETF 底稿数据交易日。
完成后必须按 Skill 第四节自动投递：优先保存至 stock_data_reports/paper_trading/accounts/deyong_etf_weekly/orders_inbox/order_YYYYMMDD.json（若只能新建 Google Doc 则命名为 ORDER_deyong_etf_weekly_YYYYMMDD）；若无 Drive 写入权限，请用 Gmail 发送主题为 [ORDER][deyong_etf_weekly][YYYY-MM-DD] 的邮件给我自己，正文保留唯一一个 ```json 代码块。
```

---

## 四、合作伙伴接入（`liuhongjing_daily` / `xukai_daily`）

支持两种零人工干预方式，任选其一：

1. **Gemini + 共享 Google Drive**：伙伴安装最新版 `SKILL.md`，在「已安排」里把上方 `deyong_daily` 模板中的账户 ID 替换为 `liuhongjing_daily` / `xukai_daily` 即可。若管理员只给伙伴开放 Excel 编辑权而未开放 `orders_inbox/` 写入权，伙伴改走方式 2。
2. **ChatGPT Tasks / 邮件转发（推荐默认）**：伙伴的 AI 定时任务使用 [`prompts/PROMPT_模拟盘通用提示词.md`](../../prompts/PROMPT_模拟盘通用提示词.md)，把输出邮件（或自动转发规则）发送到管理员 Gmail：
   - 推荐邮件标题严格为：`[ORDER][liuhongjing_daily][YYYY-MM-DD]`（或 `[ORDER][xukai_daily][YYYY-MM-DD]`）；
   - 或者在 `CONFIG.SENDER_TO_ACCOUNT` 中绑定伙伴固定发件邮箱，只要邮件正文含 `as_of` 与 `decisions` 的 ```` ```json ```` 代码块即可自动识别并入箱。

---

## 五、常见问题与排查

| 现象 | 原因与处理 |
| :--- | :--- |
| **`paper_inbox_error` 出现 `account_id_mismatch`** | 订单 JSON 中声明的 `account_id` 与所在 `orders_inbox/` 目录账户不一致，后端引擎已主动拒收防串户。检查 AI 提示词里的 `account_id` 是否写错。 |
| **`accounts/<aid>/processed_gdocs/` 多了文件** | 正常现象：GAS 已成功把 Google Doc 转成纯文本 `order_YYYYMMDD.json` 并把原 Doc 移走归档，避免本地报 `unsupported_gdoc`。 |
| **`accounts/<aid>/failed_gdocs/` 出现文件** | 某份 Google Doc 缺少有效 ```` ```json ```` 块、日期非法、重复股票代码或 `account_id` 不匹配，GAS 已将其隔离并发送告警邮件，修正后重投即可。 |
| **08:50 收到「盘前缺单提醒」邮件** | 当日 `dailyRequired` 账户在 08:50 仍未收到底稿交易日对应的订单文件。请检查对应 AI 定时任务是否执行失败或漏发，并在 `09:25` 截单前补投。 |
| **平时没收到任何邮件** | 正常现象：全链路成功且无缺单时 GAS 完全静默，零打扰。 |
