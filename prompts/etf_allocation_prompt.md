# C 线提示词：每周大类资产 ETF 中长线配置与轮动

> **适用范围**：**仅适用于 C 线跨资产 ETF 模拟盘**（如 `deyong_etf_weekly`），与个股 A/B 线物理隔离、独立账户对比净值。
> **适用场景**：每周五盘后（建议 19:40，或周末）读取 `etf_allocation_report_latest.md` 与 `paper_trading/accounts/<你的ETF账户>/portfolio_latest.md`，过滤短期噪音，执行中长线大类资产轮动与风险平价再平衡。
> **Gemini 用户**：直接上传同目录下的 `SKILL_ETF.md` 创建 `etf-asset-allocator` Skill 即可；ChatGPT 用户直接复制 `SKILL_ETF.md` 正文建独立每周五定时任务即可。
