# A股数据库项目

一个基于 SQLite + akshare 的A股数据抓取/存储项目，用于量化选股和回测。

## 重要说明：为什么要在你自己电脑上跑

这个项目的代码是在沙盒环境里写的，沙盒对外网访问做了白名单限制，无法连接东方财富/新浪等财经数据接口（能装akshare这个包，但调不通它背后请求的API）。所以：

- 我已经验证过：数据库建表、写入、查询的逻辑用模拟数据跑通了，没有问题。
- 真实的股票数据抓取，需要你在自己电脑（能正常访问外网）上跑 `main.py`。

## 项目结构

```
a_stock_db/
├── schema.sql          建表SQL（含 stock_rating 评级表）
├── db.py                数据库连接/初始化
├── fetch_basic.py        抓股票基本信息（代码、名称、市值）
├── fetch_daily.py        抓日线行情（开高低收、成交量、涨跌幅）
├── fetch_financial.py    抓财务指标（ROE、每股收益、负债率）
├── rating.py              规则打分核心逻辑（价值/动量/质量三因子）
├── rate_stocks.py         批量评级脚本（规则打分 + 可选大模型点评）
├── llm_rating.py          组装股票上下文，调用Claude API生成点评
├── mcp_server.py          MCP server，供Claude Desktop/Code等大模型客户端检索/评级
├── main.py                一键运行入口（抓数据+跑评级）
├── query_examples.py      选股/回测查询示例
└── requirements.txt
```

## 快速开始

```bash
# 1. 安装依赖（Python的依赖管理，约等于Java里的 pom.xml / build.gradle）
pip install -r requirements.txt

# 2. 一键初始化 + 抓取（默认抓近90天行情，用于快速验证流程）
python main.py

# 3. 如果第2步顺利，再抓全历史数据（耗时更长，几十分钟到1小时+，看股票数量）
python main.py --start 20190101 --end 20260709
```

跑完之后，当前目录下会生成 `a_stock.db`，可以用 [DB Browser for SQLite](https://sqlitebrowser.org/)（图形界面，类似Java开发者常用的DataGrip/Navicat）直接打开查看。

## 只抓少量股票先测试

第一次跑建议先用几只股票验证整条链路，别一上来就抓全市场5000+只：

```bash
python fetch_basic.py                          # 先把全市场代码列表建好（这个接口一次性返回，很快）
python fetch_daily.py --codes 600519,000001,300750 --start 20240101
python fetch_financial.py --codes 600519,000001,300750
python focus_pool.py                              # 更新 focus_pool.json 中的重点股票池
python focus_pool.py --skip-flow --skip-boards   # 东财限流时的轻量日更
python focus_pool.py --financial-only             # 只补新披露财务报告
python query_examples.py                       # 跑一下选股示例
```

重点池自动更新（macOS）：已提供 `launchd/com.stockdata.focus-pool.plist`，每个工作日 18:15 自动执行 `focus_pool.py`。日志保存在 `logs/focus_pool.launchd.out.log` 和 `logs/focus_pool.launchd.err.log`。
每次运行都会先检查重点池近 250 个本地交易日的缺失日线和不完整 OHLCV 字段，自动把最早缺口纳入回补；更新后复检行情、财务核心字段、估值快照和新闻覆盖，并将未修复项写入 `fetch_log` 的 `focus_pool_audit` 任务。

## 股票评级：规则打分 + 大模型点评

评级逻辑分两层，分别对应"量化模型"和"大模型"两种分析方式：

1. **规则打分**（`rating.py` / `rate_stocks.py`）：纯Python计算，不调用任何大模型，几秒钟跑完全市场。
   用现有的行情+财务数据算出三个因子，各自在全市场做分位数排名转成0-100分：
   - 价值因子：简易PE（收盘价/EPS），越低分越高
   - 动量因子：近20个交易日涨跌幅，越强分越高
   - 质量因子：ROE、毛利率、负债率加权，越健康分越高
   - 综合得分加权后映射成 A/B/C/D/F 五档评级，写入 `stock_rating` 表

   ```bash
   python rate_stocks.py                    # 跑一遍全市场规则打分
   ```

2. **大模型点评**（`llm_rating.py`）：把某只股票的行情、财务、量化因子得分打包成结构化上下文，
   交给Claude生成一段有理由、有风险提示的点评文字。这一步调用API有成本和延迟，
   建议只对规则打分排名靠前的股票跑，而不是全市场跑：

   ```bash
   export ANTHROPIC_API_KEY=你的key
   pip install anthropic
   python rate_stocks.py --with-llm --top 20    # 规则打分 + 对Top20跑大模型点评
   ```

## 让大模型直接检索这个数据库（MCP server）

这是解决"用大模型分析股票，苦于没有稳定数据源"的关键一步：把数据库包装成MCP server，
让Claude Desktop / Claude Code 之类的客户端在对话中直接调用工具查数据，而不是靠大模型自己"记忆"或瞎编股票数据。

`mcp_server.py` 暴露了两类工具：

- **固定工具**（速度快、返回结构稳定）：`get_stock_snapshot(code)` 查个股快照、`screen_stocks(min_score)` 按评级筛股、
  `get_price_history(code, days)` 查走势、`refresh_ratings()` 重新跑规则打分
- **text-to-SQL工具**（灵活，应对"临时起意"的问题）：`get_schema()` 先让大模型看懂表结构，
  `run_sql(query)` 让大模型自己拼SQL去查，比如"帮我找负债率低于30%且最近20天涨幅为负的股票"这种没有预设工具能覆盖的问法。
  `run_sql` 只允许 `SELECT`/`WITH` 开头、且过滤了 `INSERT/UPDATE/DELETE/DROP/ALTER` 等关键字，防止大模型误操作改坏数据库。

接入步骤：

```bash
pip install mcp
mcp dev mcp_server.py     # 本地调试，会打开一个可以手动调用工具测试的界面
```

正式接入Claude Desktop，编辑配置文件 `claude_desktop_config.json`：

```json
{
  "mcpServers": {
    "a-stock-db": {
      "command": "python",
      "args": ["/你的绝对路径/a_stock_db/mcp_server.py"]
    }
  }
}
```

重启Claude Desktop后，直接在对话里问"帮我看看600519最近的评级和走势"，Claude会自动调用这几个工具取真实数据来回答，而不是凭训练数据里的旧印象胡编。

## 给Java背景的几个关键概念类比

| Python | Java 类比 |
|---|---|
| `pip install -r requirements.txt` | `mvn install` / `gradle build`，requirements.txt 就是 pom.xml 的依赖列表 |
| `sqlite3.connect(...)` | `DriverManager.getConnection(...)` |
| `with get_conn() as conn:` | try-with-resources，自动 commit/rollback/close |
| pandas `DataFrame` | 一张内存表，可以理解成 `List<Map<String,Object>>`，但自带按列计算（求均线、算收益率）的能力，比手写循环方便很多 |
| `df.iterrows()` | `for (Map row : list)` 遍历 |
| akshare 的函数调用 | 封装好的 HTTP Client + 反序列化，直接给你返回 DataFrame，不用自己写 requests + JSON解析 |
| `argparse` | picocli / Spring Boot 的命令行参数解析 |
| `ON CONFLICT ... DO UPDATE` (SQLite) | JPA里的 `save`（有则更新、无则插入），也叫 upsert |
| `@mcp.tool()` 装饰器 | 类似Spring里的 `@RestController` + `@GetMapping`，把一个普通函数暴露成外部（这里是大模型）可调用的接口，函数的docstring就是接口文档，大模型靠它理解这个工具是干嘛的 |
| `run_sql` 的关键字过滤 | 类似给数据库账号只开 SELECT 权限，或者Java里的SQL防注入校验，防止外部调用方（大模型）执行破坏性操作 |

## 后续可以扩展的方向

- 增量更新：`fetch_daily.py` 目前每次是全量覆盖时间范围，可以改成只抓"数据库里没有的最新几天"，加快日常更新速度。
- 定时任务：每天收盘后自动跑一次 `fetch_daily.py` + `rate_stocks.py`，可以用 Cowork 里的定时任务功能，或者本地用 cron / Windows 计划任务，让评级数据保持每天更新。
- 补充估值指标：现在的价值因子是用"收盘价/EPS"简易估算PE，如果想要更准的PE/PB/PS，可以再加一个 `fetch_valuation.py` 抓 `ak.stock_zh_a_spot_em()` 里现成的市盈率、市净率字段，直接入库，不用自己算。
- 评级历史回测：`stock_rating` 表按日期存了每次评级，攒够几个月数据后可以验证"A档评级的股票后续20天平均收益是不是真的比F档高"，这是量化里检验因子有效性的常规做法。
- akshare 接口字段可能随版本变化，如果报 KeyError，先 `print(df.columns)` 看实际返回的列名再调整代码。
