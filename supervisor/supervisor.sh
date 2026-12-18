#!/usr/bin/env bash
# Keep long-running services alive. Run it every minute (launchd or cron).
#
# Reads $SERVICES_DIR/*.service, one per service, as key=value lines:
#   session=  tmux session name (required)
#   command=  shell command to run inside the session (required)
#   cwd=      working directory (default: $HOME)
#   enabled=  anything but 0/false/no/off keeps the service on (default: 1)
# To stop a service, set enabled=0 first, then kill its tmux session.
#
# SERVICES_DIR defaults to ~/.agent-thread-bridge/services; TMUX_SOCKET picks a
# private tmux server; SUPERVISOR_LOG appends there instead of stderr.
set -euo pipefail

services_dir=${SERVICES_DIR:-$HOME/.agent-thread-bridge/services}
tmux_cmd=(tmux)
[[ -n "${TMUX_SOCKET:-}" ]] && tmux_cmd+=(-L "$TMUX_SOCKET")

log() {
  local line
  line="$(date '+%Y-%m-%dT%H:%M:%S') $*"
  if [[ -n "${SUPERVISOR_LOG:-}" ]]; then echo "$line" >>"$SUPERVISOR_LOG"; else echo "$line" >&2; fi
}

trim() {
  local s=$1
  s=${s#"${s%%[![:space:]]*}"}
  printf '%s' "${s%"${s##*[![:space:]]}"}"
}

start_service() {
  local file=$1 session='' command='' cwd=$HOME enabled=1 key value
  # Parse as data; never source the file.
  while IFS='=' read -r key value || [[ -n "$key" ]]; do
    key=$(trim "$key"); value=$(trim "$value")
    case "$key" in
      session) session=$value ;;
      command) command=$value ;;
      cwd) cwd=${value/#\~/$HOME} ;;
      enabled) enabled=$value ;;
    esac
  done <"$file"

  case "$enabled" in 0 | false | no | off) return 0 ;; esac
  if [[ -z "$session" || -z "$command" ]]; then
    log "skip $file: session and command are required"
    return 0
  fi
  if "${tmux_cmd[@]}" has-session -t "=$session" 2>/dev/null; then
    return 0
  fi
  if [[ ! -d "$cwd" ]]; then
    log "skip $session: cwd $cwd does not exist"
    return 0
  fi
  if "${tmux_cmd[@]}" new-session -d -s "$session" -c "$cwd" "$command"; then
    log "started $session"
  else
    log "failed to start $session"
  fi
}

shopt -s nullglob
for file in "$services_dir"/*.service; do
  start_service "$file" || log "error while handling $file"
done
