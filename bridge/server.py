"""OpenAI-compatible HTTP bridge that gives every chat thread its own agent session.

Each request is mapped to a thread key. The first turn of a thread starts a fresh
`claude -p` run; later turns pass `--resume <session_id>` and send only the
messages the agent has not seen yet. Standard library only.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|_KEY", re.IGNORECASE)
ALWAYS_ALLOWED_ENV = frozenset({"ANTHROPIC_API_KEY"})
RESUME_FAILED = re.compile(r"no conversation found|session .*not found|could not resume", re.I)
CLARIFY_TAIL = re.compile(r"```clarify\s*(\{.*\})\s*```\s*\Z", re.DOTALL)
CLARIFY_HINT = (
    "\n\n[bridge note] If you cannot continue without an answer from the user, end your "
    "reply with one fenced block and nothing after it:\n"
    '```clarify\n{"question": "...", "choices": ["...", "..."]}\n```\n'
    "`choices` is optional. Otherwise answer normally."
)
# (markers, HTTP status, message). Checked only when a run has failed.
FAILURE_KINDS: tuple[tuple[tuple[str, ...], int, str], ...] = (
    (("usage limit", "rate limit", "quota", "limit reached"), 429,
     "The agent hit its usage limit. Try again later."),
    (("not logged in", "/login", "invalid api key", "unauthorized", "authentication"), 502,
     "The agent is signed out. Sign in on the bridge host and retry."),
    (("overloaded",), 503, "The model is overloaded. Try again in a minute."),
)


@dataclass(frozen=True)
class Config:
    host: str = "127.0.0.1"
    port: int = 8650
    token: str = ""
    state_path: Path = Path.home() / ".agent-thread-bridge" / "sessions.json"
    agent_cmd: str = "claude"
    timeout: float = 600.0
    cwd: str | None = None
    env_allow: frozenset[str] = frozenset()
    model_name: str = "claude-code"

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Config:
        d = cls()
        allow = {n.strip() for n in env.get("BRIDGE_ENV_ALLOW", "").split(",") if n.strip()}
        return cls(
            host=env.get("BRIDGE_HOST", d.host),
            port=int(env.get("BRIDGE_PORT", d.port)),
            token=env.get("BRIDGE_TOKEN", ""),
            state_path=Path(env.get("BRIDGE_STATE", str(d.state_path))).expanduser(),
            agent_cmd=env.get("BRIDGE_AGENT_CMD", d.agent_cmd),
            timeout=float(env.get("BRIDGE_TIMEOUT", d.timeout)),
            cwd=env.get("BRIDGE_CWD") or None,
            env_allow=frozenset(allow),
            model_name=env.get("BRIDGE_MODEL_NAME", d.model_name),
        )


class SessionStore:
    """Thread key -> {session_id, seen}, persisted as JSON with atomic replace."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def get(self, key: str) -> dict[str, Any]:
        with self._lock:
            return dict(self._load().get(key, {}))

    def put(self, key: str, value: dict[str, Any]) -> None:
        with self._lock:
            data = self._load()
            data[key] = value
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)


def scrub_env(env: Mapping[str, str], allow: frozenset[str], thread: str | None) -> dict[str, str]:
    """Copy `env` without secret-looking variables, tagged with the thread id."""
    keep = ALWAYS_ALLOWED_ENV | allow
    out = {k: v for k, v in env.items() if k in keep or not SECRET_NAME.search(k)}
    if thread:
        out["BRIDGE_THREAD_ID"] = thread
    return out


@dataclass
class AgentRun:
    session_id: str | None = None
    texts: list[str] = field(default_factory=list)
    result: str | None = None
    is_error: bool = False
    returncode: int = 0
    stderr: str = ""
    timed_out: bool = False

    @property
    def failed(self) -> bool:
        return self.timed_out or self.is_error or self.returncode != 0

    @property
    def text(self) -> str:
        return (self.result if self.result is not None else "\n\n".join(self.texts)).strip()

    @property
    def diagnostics(self) -> str:
        return f"{self.text}\n{self.stderr}"


def consume_event(line: str, run: AgentRun, on_text: Callable[[str], None] | None) -> None:
    """Fold one stream-json line into `run`. Unknown event types are ignored."""
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return
    if not isinstance(event, dict):
        return
    if isinstance(event.get("session_id"), str):
        run.session_id = event["session_id"]
    if event.get("type") == "assistant":
        content = (event.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                if on_text:
                    on_text(block["text"])
                run.texts.append(block["text"])
    elif event.get("type") == "result":
        if isinstance(event.get("result"), str):
            run.result = event["result"]
        run.is_error = bool(event.get("is_error"))


def run_agent(cfg: Config, prompt: str, *, resume: str | None, system: str,
              thread: str | None, on_text: Callable[[str], None] | None = None) -> AgentRun:
    """Run one agent turn as a child process and parse its stream-json output."""
    cmd = [*shlex.split(cfg.agent_cmd), "-p", prompt,
           "--output-format", "stream-json", "--verbose"]
    if resume:
        cmd += ["--resume", resume]
    elif system:
        cmd += ["--append-system-prompt", system]
    run = AgentRun()
    with tempfile.TemporaryFile("w+") as err:
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=err, stdin=subprocess.DEVNULL, text=True,
                cwd=cfg.cwd, start_new_session=True,
                env=scrub_env(os.environ, cfg.env_allow, thread))
        except OSError as exc:
            return AgentRun(is_error=True, returncode=127, stderr=f"cannot start agent: {exc}")

        def kill() -> None:
            run.timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        timer = threading.Timer(cfg.timeout, kill)
        timer.start()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                consume_event(line, run, on_text)
            run.returncode = proc.wait()
        finally:
            timer.cancel()
        err.seek(0)
        run.stderr = err.read()[-2000:]
    return run


def message_text(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content
                         if isinstance(p, dict) and p.get("type") == "text")
    return content if isinstance(content, str) else ""


def render_new(messages: list[Mapping[str, Any]]) -> str:
    """Only user and tool messages are delivered; the agent already knows the rest."""
    parts = []
    for m in messages:
        if m.get("role") == "user":
            parts.append(message_text(m))
        elif m.get("role") == "tool":
            parts.append("[tool result] " + message_text(m))
    return "\n\n".join(p for p in parts if p.strip())


def flatten(messages: list[Mapping[str, Any]]) -> str:
    """Whole history as one prompt, for stateless calls and fresh sessions."""
    convo = [m for m in messages if m.get("role") != "system"]
    if len(convo) == 1 and convo[0].get("role") == "user":
        return message_text(convo[0])
    return "\n\n".join(f"{str(m.get('role', 'user')).capitalize()}: {message_text(m)}"
                       for m in convo)


def has_clarify_tool(tools: Any) -> bool:
    return any(isinstance(t, dict) and (t.get("function") or {}).get("name") == "clarify"
               for t in tools or [])


def split_clarify(text: str) -> tuple[str, dict[str, Any] | None]:
    """Return (prose, tool_call) when `text` ends with a valid clarify block."""
    start = text.rfind("```clarify")
    match = CLARIFY_TAIL.match(text, start) if start >= 0 else None
    if not match:
        return text, None
    try:
        args = json.loads(match.group(1))
    except json.JSONDecodeError:
        return text, None
    question = args.get("question") if isinstance(args, dict) else None
    choices = args.get("choices", [])
    if not isinstance(question, str) or not question.strip():
        return text, None
    if not isinstance(choices, list) or not all(isinstance(c, str) for c in choices):
        return text, None
    payload = {"question": question, **({"choices": choices} if choices else {})}
    call = {"id": f"call_{uuid.uuid4().hex[:24]}", "type": "function",
            "function": {"name": "clarify", "arguments": json.dumps(payload, ensure_ascii=False)}}
    return text[:start].rstrip(), call


@dataclass
class Reply:
    text: str = ""
    tool_call: dict[str, Any] | None = None
    error: tuple[int, str] | None = None


def classify_failure(run: AgentRun) -> tuple[int, str]:
    if run.timed_out:
        return 504, "The agent timed out."
    haystack = run.diagnostics.lower()
    for markers, status, message in FAILURE_KINDS:
        if any(m in haystack for m in markers):
            return status, message
    return 502, f"The agent failed (exit {run.returncode}): {run.diagnostics.strip()[-300:]}"


class Bridge:
    """Turn logic: thread lookup, session resume, clarify translation."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.store = SessionStore(cfg.state_path)
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _thread_lock(self, key: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    @staticmethod
    def thread_key(body: Mapping[str, Any], header: str | None) -> str | None:
        meta = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
        for candidate in (header, body.get("user"), meta.get("thread_id")):
            if isinstance(candidate, (str, int)) and str(candidate).strip():
                return str(candidate).strip()
        return None

    def chat(self, body: Mapping[str, Any], header_thread: str | None,
             on_text: Callable[[str], None] | None = None) -> Reply:
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return Reply(error=(400, "messages must be a non-empty list"))
        key = self.thread_key(body, header_thread)
        clarify = has_clarify_tool(body.get("tools"))
        if key is None:
            return self._turn(None, messages, clarify, on_text)
        with self._thread_lock(key):
            return self._turn(key, messages, clarify, on_text)

    def _turn(self, key: str | None, messages: list[Any], clarify: bool,
              on_text: Callable[[str], None] | None) -> Reply:
        cfg = self.cfg
        system = "\n\n".join(message_text(m) for m in messages if m.get("role") == "system")
        state = self.store.get(key) if key else {}
        sid, seen = state.get("session_id"), int(state.get("seen", 0))
        if sid and seen > len(messages):  # client restarted its history
            sid = None
        tail = CLARIFY_HINT if clarify else ""
        # With clarify on, hold text back until we know whether it ends in a block.
        live = None if clarify else on_text

        run: AgentRun | None = None
        if sid:
            new = render_new(messages[seen:])
            if not new:
                return Reply(error=(400, "no new user message since the last turn"))
            run = run_agent(cfg, new + tail, resume=sid, system=system, thread=key, on_text=live)
            if run.failed and RESUME_FAILED.search(run.diagnostics):
                run = None  # session is gone; rebuild it from the history we were sent
        if run is None:
            run = run_agent(cfg, flatten(messages) + tail, resume=None, system=system,
                            thread=key, on_text=live)
        if run.failed:
            return Reply(error=classify_failure(run))
        if key and run.session_id:
            self.store.put(key, {"session_id": run.session_id, "seen": len(messages) + 1})

        text = run.text
        if clarify:
            text, call = split_clarify(text)
            return Reply(text=text, tool_call=call)
        return Reply(text=text)


def completion_body(cfg: Config, reply: Reply) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": reply.text or None}
    if reply.tool_call:
        message["tool_calls"] = [reply.tool_call]
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}", "object": "chat.completion",
        "created": int(time.time()), "model": cfg.model_name,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": "tool_calls" if reply.tool_call else "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def make_handler(bridge: Bridge) -> type[BaseHTTPRequestHandler]:
    cfg = bridge.cfg

    class Handler(BaseHTTPRequestHandler):
        server_version = "agent-thread-bridge"

        def _json(self, status: int, payload: Any) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _error(self, status: int, message: str) -> None:
            self._json(status, {"error": {"message": message, "type": "bridge_error"}})

        def _authorized(self) -> bool:
            if not cfg.token:
                return True
            given = self.headers.get("Authorization", "")
            return hmac.compare_digest(given, f"Bearer {cfg.token}")

        def do_GET(self) -> None:
            if not self._authorized():
                return self._error(401, "invalid bearer token")
            if self.path.split("?")[0] != "/v1/models":
                return self._error(404, "not found")
            self._json(200, {"object": "list", "data": [
                {"id": cfg.model_name, "object": "model", "created": 0,
                 "owned_by": "agent-thread-bridge"}]})

        def do_POST(self) -> None:
            if not self._authorized():
                return self._error(401, "invalid bearer token")
            if self.path.split("?")[0] != "/v1/chat/completions":
                return self._error(404, "not found")
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError("body must be an object")
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(400, f"bad request: {exc}")
            header = self.headers.get("X-Thread-Id")
            if body.get("stream"):
                return self._stream(body, header)
            reply = bridge.chat(body, header)
            if reply.error:
                return self._error(*reply.error)
            self._json(200, completion_body(cfg, reply))

        def _stream(self, body: dict[str, Any], header: str | None) -> None:
            cid, created = f"chatcmpl-{uuid.uuid4().hex[:24]}", int(time.time())
            alive = True

            def send(delta: dict[str, Any], finish: str | None = None) -> None:
                nonlocal alive
                if not alive:
                    return
                chunk = {"id": cid, "object": "chat.completion.chunk", "created": created,
                         "model": cfg.model_name,
                         "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                try:
                    self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                    self.wfile.flush()
                except OSError:  # client left; let the turn finish so state stays consistent
                    alive = False

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            send({"role": "assistant"})
            sent_any = False

            def on_text(text: str) -> None:
                nonlocal sent_any
                send({"content": ("\n\n" if sent_any else "") + text})
                sent_any = True

            reply = bridge.chat(body, header, on_text)
            if reply.error:
                send({"content": f"[bridge error] {reply.error[1]}"}, "stop")
            else:
                if reply.text and not sent_any:
                    send({"content": reply.text})
                if reply.tool_call:
                    send({"tool_calls": [{"index": 0, **reply.tool_call}]}, "tool_calls")
                else:
                    send({}, "stop")
            if alive:
                try:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except OSError:
                    pass
            self.close_connection = True

    return Handler


def make_server(cfg: Config) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((cfg.host, cfg.port), make_handler(Bridge(cfg)))
    server.daemon_threads = True
    return server


def main() -> None:
    cfg = Config.from_env()
    server = make_server(cfg)
    auth = "bearer auth on" if cfg.token else "no auth (loopback only!)"
    print(f"agent-thread-bridge on http://{cfg.host}:{server.server_port} ({auth})",
          file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
