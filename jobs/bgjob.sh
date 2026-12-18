#!/usr/bin/env bash
# Run a long command in a detached tmux session and notify when it ends.
#
#   bgjob.sh <label> <command> [args...]
#
# JOBS_DIR    log directory (default ~/.agent-thread-bridge/jobs)
# STALL_SEC   notify once if the log stops growing for this many seconds (0 = off)
# TMUX_SOCKET use a private tmux server (tmux -L)
# Notification routing is documented in notify.sh.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

format_duration() {
  local s=$1
  if ((s >= 3600)); then printf '%dh%02dm' $((s / 3600)) $((s % 3600 / 60))
  elif ((s >= 60)); then printf '%dm%02ds' $((s / 60)) $((s % 60))
  else printf '%ds' "$s"; fi
}

log_size() { local n; n=$(wc -c <"$1"); echo $((n)); }

# Notify once when the log has not grown for STALL_SEC seconds.
watch_stall() {
  local pid=$1 log=$2 label=$3 limit=$4
  local tick=5 last idle=0 now
  ((limit < 10)) && tick=1
  last=$(log_size "$log")
  while kill -0 "$pid" 2>/dev/null; do
    sleep "$tick"
    now=$(log_size "$log")
    if ((now != last)); then last=$now idle=0; continue; fi
    idle=$((idle + tick))
    if ((idle >= limit)); then
      "$here/notify.sh" "[stalled] $label" "No log output for $(format_duration "$idle"). Log: $log" || true
      return
    fi
  done
}

# Runs inside tmux: execute, wait, notify.
run_job() {
  local log=$1 label=$2; shift 2
  local start code=0 pid watcher=''
  start=$(date +%s)
  "$@" >>"$log" 2>&1 &
  pid=$!
  if ((${STALL_SEC:-0} > 0)); then
    watch_stall "$pid" "$log" "$label" "$STALL_SEC" &
    watcher=$!
  fi
  wait "$pid" || code=$?
  [[ -n "$watcher" ]] && kill "$watcher" 2>/dev/null || true
  local took status=done
  took=$(format_duration $(($(date +%s) - start)))
  ((code != 0)) && status=failed
  "$here/notify.sh" "[$status] $label (exit $code, $took)" "$(tail -n 15 "$log")" || true
  exit "$code"
}

if [[ "${1:-}" == "--run" ]]; then
  shift
  run_job "$@"
fi

(($# >= 2)) || { echo "usage: bgjob.sh <label> <command> [args...]" >&2; exit 2; }
label=$1; shift

jobs_dir=${JOBS_DIR:-$HOME/.agent-thread-bridge/jobs}
mkdir -p "$jobs_dir"
slug=$(printf '%s' "$label" | tr -c 'A-Za-z0-9_-' '-' | cut -c1-40)
id="$slug-$(date +%Y%m%d%H%M%S)-$$"
log="$jobs_dir/$id.log"
: >"$log"

tmux_cmd=(tmux)
[[ -n "${TMUX_SOCKET:-}" ]] && tmux_cmd+=(-L "$TMUX_SOCKET")

# A running tmux server does not inherit our environment, so forward what matters.
env_args=()
for var in BRIDGE_THREAD_ID NOTIFY_WEBHOOK_URL NOTIFY_FILE STALL_SEC TMUX_SOCKET JOBS_DIR PATH; do
  [[ -n "${!var:-}" ]] && env_args+=(-e "$var=${!var}")
done

"${tmux_cmd[@]}" new-session -d -s "job-$id" "${env_args[@]}" \
  -- bash "$here/bgjob.sh" --run "$log" "$label" "$@"
echo "started job-$id"
echo "log: $log"
