# 多账户模拟盘、在线 Excel 配置与周度复盘运维指南

- **状态**：现行生产运维手册（M3 + M4 + M5）
- **负责人**：总工程师（Antigravity）
- **最后更新**：2026-12-28
- **关联文档**：
  - [系统核心架构与设计图](../architecture/system-design.md)
  - [零 API Token 全自动模拟盘与红队复盘部署指南](zero-api-auto-trading-setup.md)
  - [生产级双源数据管线运行与验收手册](fuyao-production-pipeline.md)
  - [合作伙伴极简上手指南](../../prompts/PARTNER_GUIDE.md)

---

## 一、日常运行节奏（零 API Token 全自动闭环）

| 时间（Asia/Shanghai） | 执行主体 | 动作与产物 |
| :--- | :--- | :--- |
| **工作日 19:00** | 本机 macOS `launchd` (`run_fuyao_daily.zsh`) | ① 同步云盘各账户 Excel 自选 → ② 同步个股 v3 底稿（含单股停牌隔离）→ ③ 同步 8 只 ETF 底稿（含 QDII 折溢价）→ ④ 模拟盘次日 OHLC 撮合 + 除权除息 + 导出 5-Sheet Excel 与 `release_manifest.json` → ⑤ SQLite 本地热备 → ⑥ 周五生成周度复盘 → ⑦ 云盘冷热分离投递与邮件分发 → ⑧ 巡检密钥有效期（任一环节异常自动发 `[告警]` 邮件并返回非零码） |
| **工作日 21:00** | Gemini / ChatGPT 定时任务（A 线 `deyong_daily`） | 直读 Drive `prompts/SKILL.md` + `stock_analysis_report_latest.md` + 本账户 `portfolio_latest.md`，输出带 `account_id` 的次日 JSON 指令并自动投递至 Drive / Gmail（纯 JSON 用 `.json`，完整报告用 `.md`） |
| **每周五 21:00** | Gemini / ChatGPT 定时任务（B 线 `deyong_weekly` / C 线 `deyong_etf_weekly`） | 直读对应 `SKILL*.md` + 最新底稿与账户持仓，输出未来 1–4 周配置单（5 日窗口续挂 + 持有止损守护） |
| **每日 21:15 / 22:00 / 次日 08:50** | Google Apps Script 云端桥接器（免费） | 经 `LockService` 与 `ALLOWED_SENDERS` 授权校验后，将 Google Doc / Gmail 订单转为纯文本 `order_YYYYMMDD.json` 落盘并写入 `cloud_receipts.json`（不覆盖已有有效文件，按消息 ID 去重）；归档周六复盘报告（单调更新 `redteam_latest.md`）与经验台账；工作日 `08:30–09:20` 巡检缺单与底稿新鲜度并每日去重告警 |
| **次交易日 09:25** | 撮合引擎截单红线 | `cloud_receipts.json` / 文件 `mtime` 必须 `<= 09:25`（缺失或超期时 A 线拒收 `rejected_after_cutoff`、B/C 线顺延；已出云端收据但未同步到本地时仅暂停该账户 `waiting_for_sync`） |
| **每周六 08:00** | Gemini 定时任务（`weekly_review`） | 直读 `weekly_review_prompt.md` + `weekly_review_latest.md` + `leaderboard.md` + `redteam_lessons_ledger.md`，输出七节红队报告并自动归档；月末最后一个周六评估是否发送 `[模拟盘月度升级提案]` 邮件（月内去重，人工拍板前绝不改写交易提示词） |

---

## 二、5-Sheet 实时公式 Excel 使用与权限边界

每个启用账户在 `paper_trading/accounts/<account_id>/` 下拥有专属工作簿 `<account_id>.xlsx`：

1. **Sheet 1 `配置与自选`（唯一可编辑区，仅修改浅黄色单元格）**：
   - `B2`：初始本金（期初未成交前可调；产生首笔成交后系统自动锁定，防中途篡改基准）；
   - `B3`：单股/单标仓位上限（个股允许 `10%–50%`，默认 `40%`；ETF 默认 `50%`）；
   - `A7:E36`：自选股清单，状态列带下拉菜单（`启用` / `暂停` / `只卖不买`）。每位参与者最多额外启用 5 只，全系统动态池上限 20 只；
   - `G7:I36`：可选期初持仓录入（代码、股数、成本价）。
2. **Sheet 2 `我的钱包`（纯实时公式，严禁手改）**：
   - 总资产、可用现金、持仓股数（自动计入 `BUY + BONUS - SELL`）、市值、浮盈、已实现盈亏（自动计入 `DIVIDEND`）、成交笔数（`BUY + SELL`）、累计税费全部实时联动 Sheet 3 与 Sheet 5。
3. **Sheet 3 `交易流水`**：每晚 19:00 客观写入的不可篡改逐笔记录（含 `BUY`、`SELL`、`DIVIDEND`、`BONUS`）。
4. **Sheet 4 `净值曲线`**：每日账户净值、收益率、最大回撤与同期基准对照。
5. **Sheet 5 `最新行情`**：每晚同步的最新收盘价（个股保留 2 位小数，ETF 保留 3 位小数，互不混入）。

> **权限与格式铁律**：
> - 合作伙伴**仅开放其专属 `<account_id>.xlsx` 的编辑权限**，`orders_inbox/` 不开放人工手工编辑；
> - 在 Google Drive 在线修改 `.xlsx` 时直接以 Office 模式保存，**切勿另存为 Google Sheets (`.gsheet`)**，否则本地 Python 无法解析。

---

## 三、Gemini Skill 与跨平台定时任务配置

云盘 `stock_data_reports/prompts/` 自动同步全部最新提示词，直接复用：

- **A 线 / B 线个股（Gemini Skill）**：上传 [prompts/SKILL.md](../../prompts/SKILL.md)（内含 `name: a-share-paper-trader` 与 `prompt_version: v1.1`，已强制要求禁读 `archive/` 目录、声明 `account_id` 并执行自动投递）；
- **C 线跨资产 ETF（Gemini Skill）**：上传 [prompts/SKILL_ETF.md](../../prompts/SKILL_ETF.md)（内含 `name: etf-asset-allocator` 与 `prompt_version: v1.1`，内置 QDII 折溢价红线：溢价 `≥ 5%` 严禁新开仓）；
- **ChatGPT / 通用定时任务**：使用 [prompts/PROMPT_模拟盘通用提示词.md](../../prompts/PROMPT_模拟盘通用提示词.md) 或 [prompts/etf_allocation_prompt.md](../../prompts/etf_allocation_prompt.md)；
- **零 API Token 云端自动入箱桥接**：见 [zero-api-auto-trading-setup.md](zero-api-auto-trading-setup.md) 与 [bridge_orders_to_inbox.gs](../../deploy/gas/bridge_orders_to_inbox.gs)（自动将 Google Doc / Gmail 订单转为纯文本 `order_YYYYMMDD.json` 落盘，彻底消灭 `unsupported_gdoc`）。

> **提示词版本治理**：每次因为复盘发现系统性问题而调整 Skill 纪律时，同步递增 `prompt_version`（例如 `v1.1` → `v1.2`），并保持至少 4–8 周、20 笔以上样本后再对比 `(model, prompt_version)` 切片胜率与盈亏，避免过拟合噪声。

---

## 四、常用运维命令速查

```bash
# 1. 手动同步云盘 Excel 自选并校验新代码（生成 var/active_watch_pool.json）
python3 paper_trade.py --sync-profiles --verify-online

# 2. 手动执行全账户模拟盘撮合与结算（含导出 Excel 与同步云盘）
python3 paper_trade.py --settle

# 3. 紧急离线重跑历史补单测试时，仅人工明确需要时跳过 09:25 截单审计
python3 paper_trade.py --settle --ignore-cutoff

# 4. 手动触发 SQLite 账本在线热备（输出 var/backups/paper/paper_ledger_YYYYMMDD.db.gz，保留 14 天）
python3 paper_trade.py --backup --no-sync

# 5. 手动生成周度客观复盘底稿（忽略 --friday-only 限制，并同步云盘 reviews/）
python3 paper_review.py

# 6. 校验云盘挂载、邮箱 SMTP 与 Futu 密钥过期倒计时
python3 deliver_prod_report.py --check-config
python3 deliver_prod_report.py --check-key-expiry
```

---

## 五、异常排查与灾难恢复

| 现象 | 排查路径与处置 |
| :--- | :--- |
| **收到 `[告警] 盘后量化任务异常` 邮件** | 查看邮件正文里的异常环节名（如 `fuyao_prod_sync` / `paper_trade`），随后打开 `logs/` 下最新日志定位原因。若是动态池某只自选股异常，`run_fuyao_daily.zsh` 会自动回退核心池保底运行。 |
| **收到 Futu 密钥临期提醒** | 在本地 `.env` 检查 `FUTU_KEY_EXPIRES_AT`，于富途开发者平台轮换新 Ed25519 密钥后同步更新 `.env` 中的私钥路径与到期日。 |
| **个股底稿出现 `【停牌提示】`** | 属于正常单股停牌隔离机制（P0-5）：停牌个股不阻断其他正常标的发布；若全池陈旧或单股池停牌，门禁仍会 fail-closed 拦截。 |
| **本地 `var/paper_ledger.db` 损坏需恢复** | 停止 `launchd` 任务后，从 `var/backups/paper/` 解压最近一份健康的 `paper_ledger_YYYYMMDD.db.gz` 覆盖 `var/paper_ledger.db`，再重跑 `python3 paper_trade.py --settle` 补齐后续交易日结算即可。备份目录严禁指向 `GDRIVE_SYNC_DIR` 内。 |
| **单日订单显示 `rejected_after_cutoff`** | 说明指令文件写入时间晚于执行日 `09:25`。请检查 Gemini 定时任务触发时间（建议固定在盘后 `19:30`）及本机 Google Drive 客户端是否在线同步。 |
