#!/bin/zsh
# launchd wrapper: one hot-pool run at a time, with the Shanghai calendar date.

set -u

PROJECT_ROOT="/Users/deyong/唐德勇/02_量化研究/stock_data"
LOCK_DIR="$PROJECT_ROOT/var/locks/hot_pool_daily.lock"
export TZ="Asia/Shanghai"

mkdir -p "$PROJECT_ROOT/var/locks"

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
    print -r -- "hot_pool_daily already running (pid=$holder_pid); refusing concurrent run"
    return 75
  fi

  # A previous process ended without its shell trap (for example a power loss).
  # Only remove this task's own marker, then require the directory to be empty.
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

run_date="$(date +%Y%m%d)"
cd "$PROJECT_ROOT" || exit 1
/Users/deyong/miniconda3/bin/python3 -B hot_pool_daily.py --date "$run_date"
exit $?
