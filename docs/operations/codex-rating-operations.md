# Codex 大模型评级运行手册

> 状态：已启用（P0-05B 人工运行）  
> 负责人：Codex / 项目负责人  
> 最后更新：2026-08-08

本手册规定 Codex/GPT-5.6-sol 评级的运行频率、证据边界、持久化和复盘要求。规则模型只作为基线，不是最终评级。

## 运行频率

### 交易日：只更新证据

工作日调度继续只抓取、验证和修复数据：

- 18:15 更新重点研究池；
- 22:15 更新 25 只热门池；
- 不调用 Codex、Claude 或付费模型；
- 不自动运行规则评级。

### 周末：标准 Codex 评级

每周最后一个交易日的数据完成并通过审计后，在周末休市期间运行一次标准评级：

1. 确定 evidence_as_of，通常使用周六日期以包含周五收盘证据；
2. 为目标范围生成严格时间截面证据包；
3. Codex/GPT-5.6-sol 独立生成主评级；
4. 校验 llm-rating-v1；
5. 导入不可变 LLM 账本；
6. 保存 Markdown 报告、JSON 原始输出、manifest 和评级范围配置。

### 交易周内：事件驱动重评

仅在以下情况新增评级：

- 财报、业绩预告或重大公告；
- 重要证据缺口被修复；
- 单日或短期出现剧烈价格变化；
- 原评级的入场、失效或退出条件被触发；
- 热门池或模拟组合范围发生变化。

事件驱动评级必须使用新的 run_key 和 run_id。旧运行禁止 UPDATE 或 DELETE。

## 标准评级内容

每只股票必须包含：

- 总体方向：long、watch 或 avoid；
- 5/20/60 日方向、预期收益区间和置信度；
- 多头逻辑与反方观点；
- 催化剂和风险；
- 入场、失效和退出条件；
- 最大研究风险暴露上限；
- 证据包哈希和逐项 evidence_id；
- 规则基线，并标明 baseline_not_final_rating。

## 生成证据包

完整热门池默认严格要求 25 只：

    python3 build_llm_evidence_packets.py \
      --db /ABSOLUTE/PATH/a_stock.db \
      --as-of YYYY-MM-DD \
      --output reports/llm/evidence/YYYY-MM-DD-hot-pool

人工小范围评级必须显式提供范围和开关：

    python3 build_llm_evidence_packets.py \
      --db /ABSOLUTE/PATH/a_stock.db \
      --as-of YYYY-MM-DD \
      --output reports/llm/evidence/RUN_NAME \
      --pool config/rating_scopes/SCOPE.json \
      --allow-partial-scope

默认路径不会接受少于或多于 25 只，避免生产热门池被静默缩小。

## 导入不可变账本

完整热门池：

    python3 import_llm_ratings.py \
      --db /ABSOLUTE/PATH/a_stock.db \
      --input reports/llm/RUN.json

人工小范围：

    python3 import_llm_ratings.py \
      --db /ABSOLUTE/PATH/a_stock.db \
      --input reports/llm/RUN.json \
      --pool config/rating_scopes/SCOPE.json \
      --allow-partial-scope

只有输出 status=imported 或同一 payload 的 status=already_imported 才算成功。协议、哈希或 evidence_id 任一错误都会整批零写入。

## 验证查询

    SELECT run_id, run_key, agent_name, model_name, model_version,
           evidence_as_of, generated_at, imported_at
    FROM llm_analysis_run
    ORDER BY run_id DESC;

    SELECT run_id, COUNT(*) AS analyses
    FROM llm_stock_analysis
    GROUP BY run_id
    ORDER BY run_id DESC;

    SELECT a.code, f.horizon_days, f.direction,
           f.expected_return_low_pct, f.expected_return_high_pct, f.confidence
    FROM llm_stock_analysis a
    JOIN llm_horizon_forecast f USING (analysis_id)
    WHERE a.run_id = ?
    ORDER BY a.code, f.horizon_days;

## 报告归档

每次运行至少保留：

- reports/llm/RUN.md：人读报告；
- reports/llm/RUN.json：原始 llm-rating-v1；
- reports/llm/evidence/RUN/manifest.json：证据包清单与哈希；
- config/rating_scopes/SCOPE.json：本次评级范围；
- 数据库中的不可变 run_id。

报告目录是本地运行产物，数据库账本是复盘的权威结构化记录。

## 结果登记与复盘

目标流程是在每个交易日检查预测是否达到 1/5/20/60 日，并登记：

- 个股绝对收益和方向命中；
- 相对沪深300或适配基准的超额收益；
- 最大有利和不利波动；
- 交易成本后的结果；
- 置信度校准。

当前 P0-05B 已能保存评级和预测；LLM 结果自动登记与模拟组合属于 P0-05C，尚未完全自动化。在 P0-05C 完成前，应保留运行记录并人工复核到期预测，不能宣称反馈闭环已完全运行。
