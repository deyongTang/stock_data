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
/Users/deyong/miniconda3/bin/python3 -B fuyao_prod_sync.py --pool config/watch_pool.json --out-dir reports/prod --skip-non-trading-day
rc=$?
print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] end fuyao_daily exit=$rc"
if [[ "$rc" -eq 0 ]]; then
  today_sh="$(date '+%Y-%m-%d')"
  /Users/deyong/miniconda3/bin/python3 -B deliver_prod_report.py --prod-dir reports/prod --expected-date "$today_sh"
  deliver_rc=$?
  print -r -- "[$(date '+%Y-%m-%d %H:%M:%S')] deliver_prod_report exit=$deliver_rc"
  if [[ "$deliver_rc" -ne 0 ]]; then
    rc="$deliver_rc"
  fi
fi
exit "$rc"
