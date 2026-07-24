# A股量化研究系统·使用指南

> 本文档描述如何用这套系统做股票研究。核心思路是两步走：  
> **第一步** 用本地算法快速筛选全市场，**第二步** 用大模型对精选标的做深度分析。

---

## 第一步：本地算法评级（全市场粗筛）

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

### 1.2 跑评级

```bash
python rate_stocks.py
# 输出：已写入 5204 条评级记录（评级日期: 2026-07-23）
```

几秒钟，全市场打完分。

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

## 第二步：大模型深度分析

### 2.1 选股逻辑：从A/B档里缩小范围

拿到评级结果后，结合以下维度挑出 3~5 只进入深度分析：

- ✅ 评级 A 或 B（基本面量化信号ok）
- ✅ 今日热榜靠前（市场在关注）
- ✅ 所属主题板块有持续性（不是一日游题材）
- ❌ 排除近期连续涨停（追高风险，分析价值低）
- ❌ 排除财务字段大量缺失的（数据库数据不够支撑分析）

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

**方式二：带LLM点评的评级**

```bash
# 对今日评分最高的20只自动生成LLM点评（需要 ANTHROPIC_API_KEY，每次有费用）
python rate_stocks.py --with-llm --top 20
```

### 2.3 大模型分析输出的结构

每次分析我会按以下格式输出（中文）：

```
1. 大模型研究评级与置信度
   → 我自己的判断：积极关注 / 关注 / 中性观察 / 谨慎 / 回避
   → 数据截止日期 + 数据质量说明

2. 评级理由（明确区分事实与推断）
   → 基本面、估值、价格走势

3. 催化剂与风险
   → 支撑上涨的可验证事件
   → 主要下行风险和证伪条件

4. 后续跟踪事项
   → 下次财报、关键价格位、需核实的信息

5. 量化数据附件
   → 本地因子分（仅作参考输入，不是最终评级）
   → 数据缺口说明
```

> ⚠️ 大模型给出的是**研究判断**，不是个性化投资建议，不涉及仓位、止损等交易层面的指导。

---

## 标准工作节奏

```
每日18:15（自动）   focus_pool.py 自动更新重点池数据
每日收盘后（手动）   python rate_stocks.py  更新全市场评级

需要分析时：
  1. 问我"今天A档/热门池里有哪些值得看的？"
  2. 我帮你从评级+热榜里筛出候选
  3. 确定目标后，说"帮我分析 XXX"
  4. 我结合本地库+网络搜索给出研究报告
```

---

## 快速参考

| 目的 | 命令/操作 |
|---|---|
| 更新今日行情 | `python daily_update.py` |
| 更新重点池全量数据 | `python focus_pool.py` |
| 跑全市场评级 | `python rate_stocks.py` |
| 生成HTML报告 | `python generate_hot_pool_report.py` |
| 导出单股数据包 | `python export_research_packet.py 600519` |
| 让大模型分析某股 | 直接对话："帮我分析 688981" |
