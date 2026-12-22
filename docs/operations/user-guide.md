# Codex 大模型 A 股交易研究系统·使用指南

> Codex/GPT-5.6-sol 是最终评级者，规则因子只作为基线附件。
> 用户说“评级”时默认执行 Codex 主评级，不运行全市场规则评级。

完整频率、证据包、不可变导入与复盘流程见 [Codex 大模型评级运行手册](codex-rating-operations.md)。

---

## 规则基线（仅在明确要求时运行）

只有用户明确要求“规则评级、量化基线、因子筛选”时才运行本节命令。规则结果不是最终评级。

### 1.1 前置条件：确保数据是新的

运行评级前，先确认数据库已更新到今日：

```bash
python3 -c "
import sqlite3
conn = sqlite3.connect('a_stock.db')
c = conn.cursor()
print('行情最新:', c.execute('SELECT MAX(trade_date) FROM daily_quote').fetchone()[0])
print('财务最新:', c.execute('SELECT MAX(report_date) FROM financial_indicator').fetchone()[0])
print('评级最新:', c.execute('SELECT MAX(rate_date) FROM stock_rating').fetchone()[0])
conn.close()
"
```

如果行情日期不是今天（或最近交易日），先更新数据：

```bash
python focus_pool.py          # 更新重点池（每天18:15 launchd自动跑）
python daily_update.py        # 补全全市场当日行情
```

### 1.2 跑规则基线

```bash
python rate_stocks.py
# 输出：已写入 5204 条评级记录（评级日期: 2026-07-23）
```

几秒钟生成全市场规则基线，但不能把它作为 Codex 最终评级。

### 1.3 理解评级逻辑

评级是**全市场横截面百分位排名**，不是绝对值：

| 因子 | 权重 | 含义 |
|---|---|---|
| 价值 | 30% | PE 越低越好（用 收盘价/EPS 近似）|
| 动量 | 30% | 近20个交易日涨幅，越高越好 |
| 质量 | 40% | ROE越高、负债率越低越好 |

| 总分 | 评级 | 含义 |
|---|---|---|
| ≥ 80 | **A** | 全市场前20%，值得重点关注 |
| ≥ 60 | **B** | 中上，可纳入观察名单 |
| ≥ 40 | **C** | 中性 |
| ≥ 20 | **D** | 偏弱 |
| < 20 | **F** | 末位 |

> ⚠️ 评级是筛选工具，**不是买卖建议**。高分说明在当前市场中相对占优，不代表一定上涨。

### 1.4 查看评级结果

**方式一：直接问我**

> "今天A档有哪些股票？帮我按质量因子排序"  
> "热门池里哪几只是A档或B档？"

**方式二：SQL查询**

```sql
-- 今日A档股票，按总分排序
SELECT b.code, b.name, b.industry,
       r.rating, r.total_score, r.value_score, r.momentum_score, r.quality_score
FROM stock_rating r
JOIN stock_basic b ON b.code = r.code
WHERE r.rate_date = (SELECT MAX(rate_date) FROM stock_rating)
  AND r.rating = 'A'
ORDER BY r.total_score DESC
LIMIT 30;

-- 查某只股票的详细因子分
SELECT * FROM stock_rating
WHERE code = '600519'
ORDER BY rate_date DESC LIMIT 5;
```

**方式三：MCP工具（Claude Desktop连接后）**

```
screen_stocks(min_score=80, limit=20)   -- 查A档
get_stock_snapshot("600519")            -- 查单只详情
```

---

## Codex 大模型主评级

### 2.1 确定评级范围

评级范围由用户关注、热门池、模拟组合或重大事件决定，不要求股票先进入规则 A/B 档：

- 用户点名的公司或板块；
- `config/hot_pool.json` 中的热门池；
- 已进入模拟组合或接近入场、失效、退出条件的股票；
- 财报、公告、数据补齐或剧烈价格变化触发的股票。

### 2.2 触发大模型分析

**方式一（推荐）：直接对话**

直接告诉我你想分析哪只股票：

> "帮我分析一下中芯国际（688981）"  
> "对比一下兆易创新和澜起科技，哪只更值得关注？"  
> "热门池里A档的几只，从基本面角度帮我梳理一下"

我会自动执行以下流程：
1. 查本地数据库（行情/财务/评级/资金流/新闻/概念）
2. 搜索网络获取最新公告/业绩/政策信息
3. 综合两个数据源，输出研究报告

**旧方式：规则评级后的 LLM 短点评**

```bash
# 对今日评分最高的20只自动生成LLM点评（需要 ANTHROPIC_API_KEY，每次有费用）
python rate_stocks.py --with-llm --top 20
```

该命令不是 `llm-rating-v1` 正式评级，不进入当前 Codex 主流程。

### 2.3 大模型分析输出的结构

每次分析我会按以下格式输出（中文）：

```
1. Codex 大模型主评级
   → long / watch / avoid
   → 数据截止日期、数据质量和总体置信度

2. 5/20/60 日预测
   → 方向、预期收益区间、各周期置信度

3. 多头逻辑与反方观点
   → 明确区分事实、推断和反证

4. 催化剂、风险和交易条件
   → 入场条件、失效条件和退出条件

5. 证据和附件
   → evidence_id、数据日期和缺失项
   → 规则基线（非最终评级）
```

> ⚠️ 大模型给出的是**研究判断**，不是个性化投资建议，不涉及仓位、止损等交易层面的指导。

---

## 标准工作节奏

```
交易日收盘后（自动）：
  更新、验证和修复行情、财务、新闻、估值与资金流，不调用大模型。

周末休市：
  使用周五完整证据包，由 Codex/GPT-5.6-sol 生成标准评级并写入不可变账本。

交易周内：
  财报、公告、数据补齐、剧烈涨跌或失效条件触发时，新增事件驱动评级。

复盘：
  到达 1/5/20/60 个交易日后登记实际结果；旧评级不修改。
```

---

## 快速参考

| 目的 | 命令/操作 |
|---|---|
| 更新今日行情 | `python daily_update.py` |
| 更新重点池全量数据 | `python focus_pool.py` |
| 跑规则基线（非最终评级） | `python rate_stocks.py` |
| 生成HTML报告 | `python generate_hot_pool_report.py` |
| 导出单股数据包 | `python export_research_packet.py 600519` |
| 运行 Codex 正式评级 | 直接对话：“评级 688981”，并按运行手册保存和落库 |
