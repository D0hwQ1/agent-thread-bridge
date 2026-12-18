#!/usr/bin/env bash
# Send a notification: notify.sh <title> [body]
#
# NOTIFY_WEBHOOK_URL  Discord webhook; posts into the current thread when
#                     BRIDGE_THREAD_ID is set (the bridge sets it for the agent).
# NOTIFY_FILE         Otherwise append here. With neither set, write to stderr.
set -euo pipefail

title=${1:?usage: notify.sh <title> [body]}
body=${2:-}
message=$title
[[ -n "$body" ]] && message+=$'\n'"$body"

if [[ -n "${NOTIFY_WEBHOOK_URL:-}" ]]; then
  url=$NOTIFY_WEBHOOK_URL
  if [[ -n "${BRIDGE_THREAD_ID:-}" ]]; then
    sep='?'
    [[ "$url" == *\?* ]] && sep='&'
    url+="${sep}thread_id=${BRIDGE_THREAD_ID}"
  fi
  # Discord caps messages at 2000 characters; python3 handles the JSON escaping.
  payload=$(python3 -c 'import json, sys; print(json.dumps({"content": sys.argv[1][-1900:]}))' "$message")
  curl --silent --show-error --fail --max-time 15 \
    -H 'Content-Type: application/json' -d "$payload" "$url" >/dev/null
elif [[ -n "${NOTIFY_FILE:-}" ]]; then
  printf '%s\n---\n' "$message" >>"$NOTIFY_FILE"
else
  printf '%s\n' "$message" >&2
fi
