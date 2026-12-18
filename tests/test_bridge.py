import json
import http.client

import pytest

CLARIFY_TOOL = [{"type": "function", "function": {"name": "clarify", "parameters": {}}}]


def call(client, body, headers=None, method="POST", path="/v1/chat/completions"):
    conn = http.client.HTTPConnection("127.0.0.1", client.port, timeout=30)
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    conn.request(method, path, json.dumps(body) if body is not None else None, hdrs)
    resp = conn.getresponse()
    raw = resp.read().decode()
    conn.close()
    return resp.status, raw


def chat(client, messages, thread="t1", **extra):
    headers = {"X-Thread-Id": thread} if thread else {}
    status, raw = call(client, {"messages": messages, **extra}, headers)
    return status, json.loads(raw)


def user(text):
    return {"role": "user", "content": text}


def assistant(text):
    return {"role": "assistant", "content": text}


def prompts(client):
    return [r["argv"][r["argv"].index("-p") + 1] for r in client.argv_log()]


def test_models(make_bridge):
    status, raw = call(make_bridge(), None, method="GET", path="/v1/models")
    assert status == 200 and json.loads(raw)["data"][0]["id"] == "claude-code"


def test_resume_sends_only_new_messages(make_bridge):
    c = make_bridge()
    _, first = chat(c, [user("one")])
    assert first["choices"][0]["message"]["content"] == "echo: one"
    history = [user("one"), assistant("echo: one"), user("two")]
    _, second = chat(c, history)
    assert second["choices"][0]["message"]["content"] == "echo: two"

    first_run, second_run = c.argv_log()
    assert "--resume" not in first_run["argv"]
    sid = second_run["argv"][second_run["argv"].index("--resume") + 1]
    assert sid.startswith("sess-")
    assert prompts(c) == ["one", "two"]


def test_system_prompt_only_on_fresh_session(make_bridge):
    c = make_bridge()
    system = {"role": "system", "content": "be brief"}
    chat(c, [system, user("a")])
    chat(c, [system, user("a"), assistant("echo: a"), user("b")])
    fresh, resumed = (r["argv"] for r in c.argv_log())
    assert fresh[fresh.index("--append-system-prompt") + 1] == "be brief"
    assert "--append-system-prompt" not in resumed


def test_threads_are_isolated(make_bridge):
    c = make_bridge()
    chat(c, [user("a1")], thread="A")
    chat(c, [user("b1")], thread="B")
    chat(c, [user("a1"), assistant("echo: a1"), user("a2")], thread="A")
    runs = c.argv_log()
    assert [("--resume" in r["argv"]) for r in runs] == [False, False, True]
    assert prompts(c) == ["a1", "b1", "a2"]
    assert runs[2]["env"]["BRIDGE_THREAD_ID"] == "A"
    assert runs[1]["env"]["BRIDGE_THREAD_ID"] == "B"


def test_thread_key_falls_back_to_user_then_metadata(make_bridge):
    c = make_bridge()
    chat(c, [user("x")], thread=None, user="U1")
    chat(c, [user("x"), assistant("echo: x"), user("y")], thread=None, user="U1")
    chat(c, [user("m")], thread=None, metadata={"thread_id": "M1"})
    runs = c.argv_log()
    assert "--resume" in runs[1]["argv"]
    assert runs[2]["env"]["BRIDGE_THREAD_ID"] == "M1"


def test_stateless_flattens_history(make_bridge):
    c = make_bridge()
    history = [user("hi"), assistant("hello"), user("again")]
    chat(c, history, thread=None)
    chat(c, history, thread=None)
    runs = c.argv_log()
    assert all("--resume" not in r["argv"] for r in runs)
    assert all("BRIDGE_THREAD_ID" not in r["env"] for r in runs)
    assert prompts(c)[0] == "User: hi\n\nAssistant: hello\n\nUser: again"


def test_clarify_becomes_tool_call(make_bridge):
    c = make_bridge()
    status, body = chat(c, [user("ASK: deploy?")], tools=CLARIFY_TOOL)
    choice = body["choices"][0]
    assert status == 200 and choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] == "Which branch?"
    call_ = choice["message"]["tool_calls"][0]
    assert call_["function"]["name"] == "clarify"
    assert json.loads(call_["function"]["arguments"]) == {
        "question": "Which branch?", "choices": ["main", "dev"]}
    assert "```clarify" in prompts(c)[0]  # the hint reached the agent


def test_clarify_ignored_without_tool(make_bridge):
    c = make_bridge()
    _, body = chat(c, [user("ASK: deploy?")])
    assert body["choices"][0]["finish_reason"] == "stop"
    assert "```clarify" in body["choices"][0]["message"]["content"]


def test_malformed_clarify_stays_text(make_bridge):
    c = make_bridge()
    _, body = chat(c, [user("ASK:BAD")], tools=CLARIFY_TOOL)
    choice = body["choices"][0]
    assert choice["finish_reason"] == "stop"
    assert "tool_calls" not in choice["message"]
    assert "oops" in choice["message"]["content"]


def test_tool_message_is_delivered_after_clarify(make_bridge):
    c = make_bridge()
    _, body = chat(c, [user("ASK: go")], tools=CLARIFY_TOOL)
    tc = body["choices"][0]["message"]["tool_calls"]
    history = [user("ASK: go"), {"role": "assistant", "content": None, "tool_calls": tc},
               {"role": "tool", "tool_call_id": tc[0]["id"], "content": "main"}]
    chat(c, history, tools=CLARIFY_TOOL)
    assert prompts(c)[1].startswith("[tool result] main")


def parse_sse(raw):
    lines = [ln[len("data: "):] for ln in raw.splitlines() if ln.startswith("data: ")]
    assert lines[-1] == "[DONE]"
    return [json.loads(ln) for ln in lines[:-1]]


def test_sse_shape(make_bridge):
    c = make_bridge()
    status, raw = call(c, {"messages": [user("stream me")], "stream": True},
                       {"X-Thread-Id": "s"})
    chunks = parse_sse(raw)
    assert status == 200
    assert {ch["object"] for ch in chunks} == {"chat.completion.chunk"}
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant"}
    text = "".join(ch["choices"][0]["delta"].get("content", "") for ch in chunks)
    assert text == "echo: stream me"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"


def test_sse_clarify_tool_call(make_bridge):
    c = make_bridge()
    _, raw = call(c, {"messages": [user("ASK: x")], "stream": True, "tools": CLARIFY_TOOL},
                  {"X-Thread-Id": "s"})
    chunks = parse_sse(raw)
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert chunks[-1]["choices"][0]["delta"]["tool_calls"][0]["function"]["name"] == "clarify"


def test_env_scrubbing(make_bridge, monkeypatch):
    monkeypatch.setenv("MY_SERVICE_TOKEN", "t")
    monkeypatch.setenv("DB_PASSWORD", "p")
    monkeypatch.setenv("stripe_secret", "s")
    monkeypatch.setenv("AWS_ACCESS_KEY", "k")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "keep")
    monkeypatch.setenv("CUSTOM_API_KEY", "allowed")
    monkeypatch.setenv("HARMLESS", "ok")
    c = make_bridge(env_allow=frozenset({"CUSTOM_API_KEY"}))
    chat(c, [user("env")])
    env = c.argv_log()[0]["env"]
    for dropped in ("MY_SERVICE_TOKEN", "DB_PASSWORD", "stripe_secret", "AWS_ACCESS_KEY"):
        assert dropped not in env
    assert env["ANTHROPIC_API_KEY"] == "keep"
    assert env["CUSTOM_API_KEY"] == "allowed"
    assert env["HARMLESS"] == "ok"


def test_resume_failure_recovers_with_history(make_bridge, tmp_path):
    c = make_bridge()
    chat(c, [user("one")])
    for f in (tmp_path / "fake-state").iterdir():  # agent forgets the session
        f.unlink()
    history = [user("one"), assistant("echo: one"), user("two")]
    status, body = chat(c, history)
    assert status == 200
    assert body["choices"][0]["message"]["content"].startswith("echo: User: one")
    runs = c.argv_log()
    assert ["--resume" in r["argv"] for r in runs] == [False, True, False]
    # The recovered session is stored and used on the next turn.
    chat(c, [*history, assistant("x"), user("three")])
    assert "--resume" in c.argv_log()[-1]["argv"]


def test_bearer_auth(make_bridge):
    c = make_bridge(token="s3cret")
    assert call(c, None, method="GET", path="/v1/models")[0] == 401
    body = {"messages": [user("hi")]}
    assert call(c, body)[0] == 401
    assert call(c, body, {"Authorization": "Bearer nope"})[0] == 401
    status, _ = call(c, body, {"Authorization": "Bearer s3cret"})
    assert status == 200


def test_quota_failure_is_reported_plainly(make_bridge):
    c = make_bridge()
    status, body = chat(c, [user("FAIL:quota")])
    assert status == 429 and "usage limit" in body["error"]["message"]


def test_timeout_kills_agent(make_bridge):
    c = make_bridge(timeout=1)
    status, body = chat(c, [user("SLEEP:")])
    assert status == 504 and "timed out" in body["error"]["message"]


def test_bad_requests(make_bridge):
    c = make_bridge()
    assert call(c, {"nope": 1})[0] == 400
    assert call(c, None, method="GET", path="/elsewhere")[0] == 404


@pytest.mark.parametrize("bad", ["not json", "[1]"])
def test_malformed_body(make_bridge, bad):
    c = make_bridge()
    conn = http.client.HTTPConnection("127.0.0.1", c.port, timeout=10)
    conn.request("POST", "/v1/chat/completions", bad, {"Content-Type": "application/json"})
    assert conn.getresponse().status == 400
