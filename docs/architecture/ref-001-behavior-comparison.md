# REF-001 迁移前后行为对比

> **P0-02 已使下列评分基线失效。** 该基线允许过期价格作为当日价格，并按每只股票自己的第 20 条本地行情计算动量；P0-02 改为严格同日价格、统一的完整本地行情基准日及覆盖率门槛。评分哈希不再是有效的正确性基准；详见 [P0-02 行为变更](p0-02-behavior-change.md)。事后收益回归基线不受影响。

> 状态：REF-001 验收返工中
> 固定输入库：`var/backups/a_stock_pre_refactor_20260724.db`（只读）
> 备份 SHA-256：`a56719b3a4f5b8c4c48beddd474b3f87b2b38602df10e5758956803766686ace`

所有回归测试先校验固定备份 SHA-256。测试只读评分备份；收益测试使用 Python SQLite backup API 将备份复制到 `TemporaryDirectory()`，从不连接或写入根目录生产库。

## 评分回归

使用提交 `1779166` 的旧评分实现和 `astock.rating.engine` 在同一固定备份上计算。结果按 `code` 升序，列严格为：

```text
code,name,rate_date,value_score,momentum_score,quality_score,total_score,rating
```

结果以 UTF-8 CSV 序列化：固定列顺序、LF（`\n`）换行、缺失值 `<NA>`；对完整字节流计算 SHA-256。旧、新结果逐行逐值精确比较，不使用浮点近似。

| 项目 | 结果 |
| --- | --- |
| 行数 | 5205 |
| 评级日期 | `2026-07-24` |
| 稳定哈希 | `e9ccb37f5a69e29347d00d5d50b0d358ddc822f024d6405518dc890951c51f4d` |
| 各档数量（A/B/C/D/F） | 270 / 1383 / 1900 / 1412 / 240 |

前 20 名代码（`total_score` 降序、`code` 升序处理同分）：

```text
603198,600519,000975,600351,000807,300628,600809,688578,000568,300434,
002027,002128,600993,600167,002304,002832,600938,300832,603508,002884
```

## 事后收益回归

测试从 `git show 1779166:rating_backtest.py` 载入旧实现，并以固定 `datetime.now() = 2026-07-25 12:00:00` 分别运行旧、新实现。两者都在各自的临时备份副本上运行 `compute_performance(lookback_days=90)`。

稳定业务输出排除 `id` 和 `computed_at`，列严格为：

```text
code,rate_date,rating,total_score,value_score,momentum_score,quality_score,
close_on_rate,return_5d,return_10d,return_20d,return_60d
```

结果按 `code, rate_date` 升序。UTF-8 CSV 使用固定列顺序、LF 换行、NULL `<NULL>`、浮点 `format(value, '.17g')`，再计算 SHA-256；同时对数据库查询所得的每一行 tuple 做精确比较。测试记录旧、新写入/更新行数、列名和哈希，不接受近似比较。

| 项目 | 旧实现 | 新实现 |
| --- | ---: | ---: |
| 写入/更新行数 | 23712 | 23712 |
| 业务列行数 | 23712 | 23712 |
| 稳定哈希 | `ea2ec29705ac080ba6ec780874433c24e3c20aff39d3ecb33615bdfff2fef7ad` | `ea2ec29705ac080ba6ec780874433c24e3c20aff39d3ecb33615bdfff2fef7ad` |

可复现命令：

```bash
PYTHONPYCACHEPREFIX="$(mktemp -d)" python -m unittest discover -s tests -v
```
