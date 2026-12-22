# 热门池每日调度

状态：已启用  
负责人：架构  
最后更新：2026-08-03

`com.stockdata.focus-pool` 保持原状：工作日 18:15 维护 `config/focus_pool.json` 的 7 只重点研究池。新任务 `com.stockdata.hot-pool-daily` 在工作日 22:15 运行，且只维护 `config/hot_pool.json` 的 25 只热门池。两个任务使用独立 label、日志和运行锁。22:15 是根据 2026-08-03 生产烟测调整的窗口：20:35 时腾讯只对原 24 只中的 6 只返回当日行情，延后运行可降低源端尚未出齐造成的永久缺口风险。

新任务经 `deploy/launchd/run_hot_pool_daily.zsh` 调用：

```text
/usr/bin/python3 -B hot_pool_daily.py --date <Asia/Shanghai 当日 YYYYMMDD>
```

它不会调用 `daily_update.py`、`fetch_enrich.py --all-basic`、全市场同步、无参数 `rate_stocks.py`、LLM 或付费模型。**定时任务硬性不评级**：`hot_pool_daily.py` 默认绝不执行 `run_rating`，即使全市场评级门槛满足也零写入并记录 `rating_skipped_scheduled_no_rating/success`；只有人工宿主机命令显式传 `--allow-rule-rating`（默认关闭）**且**门槛满足才评级，launchd wrapper 绝不传该参数。25 只行情不能代表完整市场，门槛不满足时同样安全跳过；数据源失败则保留已写入数据、记录 `failed` 并以非零状态退出。运行前先做一次严格超时的腾讯连通预检（OPS-004）：DNS/连接/TLS 失败分类为 `environment_network_unavailable` 并立即退出，不逐股票重试 25 次、不进入 enrich。

## 启用与回滚

首次启用于 2026-08-03。重新部署前先验证配置：

```bash
plutil -lint deploy/launchd/com.stockdata.hot-pool-daily.plist
zsh -n deploy/launchd/run_hot_pool_daily.zsh
```

安装并启用：

```bash
cp deploy/launchd/com.stockdata.hot-pool-daily.plist ~/Library/LaunchAgents/
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.stockdata.hot-pool-daily.plist
launchctl print "gui/$(id -u)/com.stockdata.hot-pool-daily"
```

回滚（停止后移除注册；库中已成功写入的数据保留）：

```bash
launchctl bootout "gui/$(id -u)/com.stockdata.hot-pool-daily"
rm ~/Library/LaunchAgents/com.stockdata.hot-pool-daily.plist
```

运行日志：`logs/hot_pool_daily.launchd.out.log` 与 `logs/hot_pool_daily.launchd.err.log`。运行锁为 `var/locks/hot_pool_daily.lock`；如果机器异常断电后锁未释放，确认没有同名任务后删除该**精确目录**再重试。

非交易日或收盘数据尚未出数为预期成功；腾讯/东财/新浪等数据源失败为任务失败，应查看日志和 `fetch_log` 后等待下一交易日，不进行突发重试。
