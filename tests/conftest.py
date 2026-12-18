import json
import shlex
import sys
import threading
from pathlib import Path

import pytest

from bridge.server import Config, make_server

FAKE = Path(__file__).parent / "fake_agent.py"


class Client:
    def __init__(self, port: int, log: Path) -> None:
        self.port, self.log = port, log

    def argv_log(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def make_bridge(tmp_path, monkeypatch):
    servers = []
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "fake.jsonl"))
    monkeypatch.setenv("FAKE_STATE", str(tmp_path / "fake-state"))

    def start(**overrides) -> Client:
        opts = {"port": 0, "state_path": tmp_path / "sessions.json", "timeout": 20,
                "agent_cmd": f"{shlex.quote(sys.executable)} {shlex.quote(str(FAKE))}"}
        cfg = Config(**{**opts, **overrides})
        server = make_server(cfg)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        servers.append(server)
        return Client(server.server_port, tmp_path / "fake.jsonl")

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()
