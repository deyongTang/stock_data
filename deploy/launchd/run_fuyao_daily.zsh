#!/bin/zsh
# launchd wrapper: sync Fuyao API data for the hot pool and export the Gemini brief.

set -u

PROJECT_ROOT="/Users/deyong/唐德勇/02_量化研究/stock_data"
LOCK_DIR="$PROJECT_ROOT/var/locks/fuyao_daily.lock"
export TZ="Asia/Shanghai"

mkdir -p "$PROJECT_ROOT/var/locks" "$PROJECT_ROOT/logs" "$PROJECT_ROOT/reports"

acquire_lock() {
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    print -r -- "$$" > "$LOCK_DIR/pid"
    return 0
  fi

  local holder_pid=""
  if [[ -r "$LOCK_DIR/pid" ]]; then
    holder_pid="$(< "$LOCK_DIR/pid")"
  fi
  if [[ "$holder_pid" == <-> ]] && kill -0 "$holder_pid" 2>/dev/null; then
    print -r -- "fuyao_daily already running (pid=$holder_pid); refusing concurrent run"
    return 75
  fi

  rm -f -- "$LOCK_DIR/pid"
  rmdir "$LOCK_DIR" 2>/dev/null || return 75
  mkdir "$LOCK_DIR" || return 75
  print -r -- "$$" > "$LOCK_DIR/pid"
}

release_lock() {
  rm -f -- "$LOCK_DIR/pid"
  rmdir "$LOCK_DIR" 2>/dev/null || true
}

if acquire_lock; then
  :
else
  lock_status=$?
  exit "$lock_status"
fi
trap release_lock EXIT HUP INT TERM

cd "$PROJECT_ROOT" || exit 1
print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] start fuyao_daily"

ACTIVE_POOL="var/active_watch_pool.json"
CORE_POOL="config/watch_pool.json"
used_pool="$CORE_POOL"
fail_steps=""

/Users/deyong/miniconda3/bin/python3 -B paper_trade.py --sync-profiles --verify-online --active-pool "$ACTIVE_POOL"
prof_rc=$?
print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] sync_profiles exit=$prof_rc"
if [[ "$prof_rc" -eq 0 && -f "$ACTIVE_POOL" ]]; then
  used_pool="$ACTIVE_POOL"
else
  print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] [warn] sync_profiles failed or pool missing; fallback to $CORE_POOL"
  used_pool="$CORE_POOL"
fi

/Users/deyong/miniconda3/bin/python3 -B fuyao_prod_sync.py --pool "$used_pool" --out-dir reports/prod --skip-non-trading-day
rc=$?
if [[ "$rc" -ne 0 && "$used_pool" != "$CORE_POOL" ]]; then
  print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] [warn] fuyao_prod_sync failed with $used_pool (exit=$rc); retrying with core pool $CORE_POOL"
  used_pool="$CORE_POOL"
  /Users/deyong/miniconda3/bin/python3 -B fuyao_prod_sync.py --pool "$CORE_POOL" --out-dir reports/prod --skip-non-trading-day
  rc=$?
fi

print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] end fuyao_daily exit=$rc pool=$used_pool"
if [[ "$rc" -ne 0 ]]; then
  fail_steps="${fail_steps}fuyao_prod_sync(exit=$rc) "
fi

etf_rc=0
paper_rc=0
backup_rc=0
review_rc=0
deliver_rc=0
key_rc=0
if [[ "$rc" -eq 0 ]]; then
  /Users/deyong/miniconda3/bin/python3 -B etf_prod_sync.py --pool config/etf_pool.json --db var/fuyao_etf.db --out-dir reports/etf --skip-non-trading-day --sync-drive
  etf_rc=$?
  print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] etf_prod_sync exit=$etf_rc"
  if [[ "$etf_rc" -ne 0 ]]; then
    fail_steps="${fail_steps}etf_prod_sync(exit=$etf_rc) "
  fi

  today_sh="$(date '+%Y-%m-%d')"
  /Users/deyong/miniconda3/bin/python3 -B paper_trade.py --config config/paper_accounts.json --active-pool "$used_pool" --expected-date "$today_sh"
  paper_rc=$?
  print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] paper_trade exit=$paper_rc"
  if [[ "$paper_rc" -ne 0 ]]; then
    fail_steps="${fail_steps}paper_trade(exit=$paper_rc) "
  fi

  /Users/deyong/miniconda3/bin/python3 -B paper_trade.py --backup --no-sync
  backup_rc=$?
  print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] paper_backup exit=$backup_rc"
  if [[ "$backup_rc" -ne 0 ]]; then
    fail_steps="${fail_steps}paper_backup(exit=$backup_rc) "
  fi

  /Users/deyong/miniconda3/bin/python3 -B paper_review.py --friday-only
  review_rc=$?
  print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] paper_review exit=$review_rc"
  if [[ "$review_rc" -ne 0 ]]; then
    fail_steps="${fail_steps}paper_review(exit=$review_rc) "
  fi

  /Users/deyong/miniconda3/bin/python3 -B deliver_prod_report.py --prod-dir reports/prod --expected-date "$today_sh"
  deliver_rc=$?
  print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] deliver_prod_report exit=$deliver_rc"
  if [[ "$deliver_rc" -ne 0 ]]; then
    fail_steps="${fail_steps}deliver_prod_report(exit=$deliver_rc) "
  fi

  /Users/deyong/miniconda3/bin/python3 -B deliver_prod_report.py --check-key-expiry
  key_rc=$?
  print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] check_key_expiry exit=$key_rc"
  if [[ "$key_rc" -ne 0 ]]; then
    fail_steps="${fail_steps}check_key_expiry(exit=$key_rc) "
  fi

  if [[ "$deliver_rc" -ne 0 ]]; then
    rc="$deliver_rc"
  elif [[ "$paper_rc" -ne 0 ]]; then
    rc="$paper_rc"
  elif [[ "$backup_rc" -ne 0 ]]; then
    rc="$backup_rc"
  elif [[ "$review_rc" -ne 0 ]]; then
    rc="$review_rc"
  elif [[ "$etf_rc" -ne 0 ]]; then
    rc="$etf_rc"
  elif [[ "$key_rc" -ne 0 ]]; then
    rc="$key_rc"
  fi
fi

if [[ "$rc" -ne 0 ]]; then
  alert_msg="时间：$(date '+%Y-%m-%d %H:%M:%S')
最终退出码：$rc
异常环节：${fail_steps:-unknown}
使用监控池：$used_pool
请检查 logs/ 下最新日志排查。"
  /Users/deyong/miniconda3/bin/python3 -B deliver_prod_report.py --send-alert --alert-title "[告警] 盘后量化任务异常 (exit=$rc)" --alert-body "$alert_msg" || true
fi
exit "$rc"
