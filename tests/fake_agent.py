#!/usr/bin/env python3
"""Stand-in for `claude -p ... --output-format stream-json` used by the test suite.

Env: FAKE_LOG (jsonl of argv + env), FAKE_STATE (dir of known session ids).
Prompt triggers: "ASK:" emits a clarify block, "ASK:BAD" a malformed one,
"SLEEP:" hangs, "FAIL:quota" exits non-zero with a usage-limit message.
"""
import json
import os
import sys
import time
import uuid
from pathlib import Path


def emit(event: dict) -> None:
    print(json.dumps(event), flush=True)


def main(argv: list[str]) -> int:
    prompt = argv[argv.index("-p") + 1]
    resume = argv[argv.index("--resume") + 1] if "--resume" in argv else None
    if log := os.environ.get("FAKE_LOG"):
        with open(log, "a") as fh:
            fh.write(json.dumps({"argv": argv, "env": dict(os.environ)}) + "\n")

    state = Path(os.environ["FAKE_STATE"])
    state.mkdir(parents=True, exist_ok=True)
    if resume and not (state / resume).exists():
        emit({"type": "result", "subtype": "error", "is_error": True,
              "result": f"No conversation found with session ID: {resume}"})
        return 1
    sid = resume or f"sess-{uuid.uuid4().hex[:8]}"
    (state / sid).touch()

    # Real Claude Code emits hook and init events before any assistant output.
    emit({"type": "system", "subtype": "hook_started", "hook_name": "SessionStart:startup",
          "session_id": sid})
    emit({"type": "system", "subtype": "hook_response", "outcome": "success", "session_id": sid})
    emit({"type": "system", "subtype": "init", "session_id": sid, "tools": ["Bash", "Read"]})

    if "FAIL:quota" in prompt:
        print("Claude AI usage limit reached", file=sys.stderr)
        return 1
    if "SLEEP:" in prompt:
        time.sleep(30)
    visible = prompt.split("\n\n[bridge note]")[0]
    if "ASK:BAD" in visible:
        text = 'Need input.\n```clarify\n{"question": oops}\n```'
    elif "ASK:" in visible:
        text = ('Which branch?\n```clarify\n'
                '{"question": "Which branch?", "choices": ["main", "dev"]}\n```')
    else:
        text = f"echo: {visible}"
    emit({"type": "assistant", "session_id": sid,
          "message": {"role": "assistant", "content": [
              {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
              {"type": "text", "text": text}]}})
    emit({"type": "user", "session_id": sid, "message": {"role": "user", "content": []}})
    emit({"type": "result", "subtype": "success", "is_error": False, "result": text,
          "session_id": sid})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
