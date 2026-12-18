# agent-thread-bridge

Give every chat thread its own long-lived Claude Code session, behind an OpenAI-compatible endpoint.

## Why

I wanted to drive coding agents from my phone. Chat apps already have threads, notifications, and
a good mobile UI, so the bridge lets a chat bot (anything that speaks the OpenAI chat API, such as
a Discord bot built on Hermes Agent) talk to the `claude` CLI. One thread maps to one agent
session, so context survives between messages. Long jobs get handed to tmux and report back to the
same thread when they finish, and a small supervisor keeps the services running.

This is a trimmed, clean-room rewrite of a setup I use daily. It is small on purpose.

## Architecture

```
 chat app / bot                bridge/server.py                     agent
+--------------+  POST /v1/   +-----------------------+  claude -p  +--------+
| thread A msg | -----------> | thread key lookup     | ----------> | session|
| thread B msg |  X-Thread-Id | sessions.json         |  --resume   | A, B...|
+--------------+              | per-thread lock       |  <stream-   +--------+
       ^                      | clarify <-> tool_calls|   json>          |
       |                      +-----------------------+                  | long job?
       |   completion webhook                                            v
       +------------------------------------------ jobs/notify.sh <- jobs/bgjob.sh (tmux)

 supervisor/supervisor.sh (every minute): *.service files -> start missing tmux sessions
```

## Quick start

Requires Python 3.11+, the `claude` CLI signed in on the host, and tmux for the job tools.

```sh
BRIDGE_TOKEN=change-me python3 bridge/server.py     # listens on 127.0.0.1:8650

curl -s localhost:8650/v1/chat/completions \
  -H 'Authorization: Bearer change-me' -H 'X-Thread-Id: demo' \
  -d '{"messages":[{"role":"user","content":"Summarize this repo"}]}'
```

Point your bot's OpenAI base URL at `http://127.0.0.1:8650/v1` and have it send `X-Thread-Id`
(or the standard `user` field) per chat thread. Send the full message history each time, as
OpenAI clients do; the bridge forwards only what the agent has not seen.

Long jobs, from inside an agent session:

```sh
NOTIFY_WEBHOOK_URL=https://discord.com/api/webhooks/... jobs/bgjob.sh "full test run" make test
```

Because the bridge exports `BRIDGE_THREAD_ID` to the agent, the completion message lands in the
thread that started the job (Discord webhooks accept `?thread_id=`).

Services: copy `supervisor/examples/bridge.service` to `~/.agent-thread-bridge/services/`, then
schedule `supervisor/supervisor.sh` every minute with the launchd plist or crontab line in
`supervisor/examples/`.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `BRIDGE_HOST` / `BRIDGE_PORT` | `127.0.0.1` / `8650` | Listen address |
| `BRIDGE_TOKEN` | empty | Require `Authorization: Bearer <token>`. Empty means no auth. |
| `BRIDGE_STATE` | `~/.agent-thread-bridge/sessions.json` | Thread to session map |
| `BRIDGE_AGENT_CMD` | `claude` | Agent command, split like a shell. Add flags here. |
| `BRIDGE_TIMEOUT` | `600` | Seconds per turn; the process group is killed after this |
| `BRIDGE_CWD` | server cwd | Working directory for the agent |
| `BRIDGE_ENV_ALLOW` | empty | Comma list of secret-looking variables to pass through |
| `BRIDGE_MODEL_NAME` | `claude-code` | Name reported by `/v1/models` |
| `JOBS_DIR` | `~/.agent-thread-bridge/jobs` | bgjob logs |
| `STALL_SEC` | `0` | bgjob: notify once if the log is silent this long |
| `TMUX_SOCKET` | unset | Use `tmux -L <name>` for bgjob and the supervisor |
| `NOTIFY_WEBHOOK_URL` / `NOTIFY_FILE` | unset | Where notify.sh posts; stderr if neither |
| `SERVICES_DIR` / `SUPERVISOR_LOG` | `~/.agent-thread-bridge/services` / stderr | Supervisor |

Thread key, in order: `X-Thread-Id` header, body `user`, body `metadata.thread_id`. With no key the
call is stateless and the whole history is flattened into one prompt.

## Design decisions and trade-offs

- **One process per turn with `--resume`, not a long-lived stdin process.** Each turn runs
  `claude -p ... --resume <id>` and exits. There is no process to supervise, a crash costs one
  turn, and the state is a JSON file. The cost is process start-up on every message and no way to
  answer a permission prompt mid-turn. My private version keeps a long-lived process per thread and
  bridges permission prompts to chat buttons; that is more moving parts, and this repo does not
  do it. Pick the permission mode through `BRIDGE_AGENT_CMD` instead.
- **Send only new messages.** The store keeps `seen`, the count of messages already delivered
  (including the reply the bridge produced). The agent session holds the history, so replaying it
  would double the context. If the client's history gets shorter than `seen`, the thread restarts
  with a fresh session. This assumes the client resends the assistant reply it received.
- **Resume failure falls back once.** If the session is gone, the bridge starts a fresh one from
  the flattened history instead of failing the chat.
- **Clarify bridge.** If the request declares a `clarify` function, the bridge asks the agent to
  end a reply with a fenced `clarify` JSON block and turns a valid one into a `tool_calls`
  response. A malformed block is left as plain text, never guessed at.
- **Streaming is coarse.** SSE chunks follow the agent's assistant messages, not token deltas.
  With `clarify` declared, text is held until the reply is complete.
- **Failures are explicit.** Quota, signed-out, and overload markers map to 429, 502, and 503 with a
  plain message; a timeout is 504. There is no silent fallback to another model.
- **Per-thread lock.** Turns in one thread run in order; different threads run in parallel.
  Concurrency is bounded only by how many agents your machine and plan can run.

## Safety notes

- The child process gets a scrubbed environment: variables whose names match `TOKEN`, `SECRET`,
  `PASSWORD`, or `_KEY` (case-insensitive) are dropped, except `ANTHROPIC_API_KEY` and anything in
  `BRIDGE_ENV_ALLOW`. This lowers accidental leakage; it is not a sandbox. The agent can still
  read any file your user can.
- `NOTIFY_WEBHOOK_URL` is not scrubbed, because jobs need it. Anyone who can run commands in an agent
  session can read it. Use a webhook scoped to one channel.
- Do not run the agent with `--dangerously-skip-permissions` on a shared host, and do not expose
  the bridge beyond localhost without `BRIDGE_TOKEN` and TLS in front. Anyone who can reach it can
  run commands as the bridge's user.
- The session file is written with mode 0600. Prompts and replies are not logged by the bridge.

## Intentionally left out

Permission-prompt bridging, long-lived agent processes, token-level streaming, usage accounting
(`usage` is always zeros), multi-user isolation, rate limiting, image inputs, and tool calls other
than `clarify`. Each is a reasonable next step; none is needed to run the loop above.

## Testing

```sh
uv run --with pytest pytest -q      # or: pip install pytest && pytest -q
```

Tests use `tests/fake_agent.py`, which emits stream-json including leading hook events, honors
`--resume`, and logs its argv and environment. Job and supervisor tests use a private tmux server
(`tmux -L`) and skip when tmux is missing. The bridge was also checked by hand against a real
`claude` CLI for session resume.

## License

MIT
