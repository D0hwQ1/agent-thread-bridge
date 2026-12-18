"""bgjob and supervisor tests. Each uses a private tmux server and always kills it."""
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")


@pytest.fixture
def sock(tmp_path):
    name = f"atb-test-{uuid.uuid4().hex[:8]}"
    yield name
    subprocess.run(["tmux", "-L", name, "kill-server"], capture_output=True)


def env_for(tmp_path, sock, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NOTIFY_", "BRIDGE_"))}
    env.update(TMUX_SOCKET=sock, JOBS_DIR=str(tmp_path / "jobs"),
               NOTIFY_FILE=str(tmp_path / "notify.txt"), **extra)
    return env


def wait_for(predicate, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.2)
    return False


def has_session(sock, name):
    return subprocess.run(["tmux", "-L", sock, "has-session", "-t", f"={name}"],
                          capture_output=True).returncode == 0


def test_bgjob_notifies_on_success(tmp_path, sock):
    env = env_for(tmp_path, sock, BRIDGE_THREAD_ID="42")
    out = subprocess.run(["bash", ROOT / "jobs/bgjob.sh", "build it", "bash", "-c",
                          "echo compiling; echo done-marker"],
                         env=env, capture_output=True, text=True, check=True)
    assert "started job-build-it-" in out.stdout
    note = tmp_path / "notify.txt"
    assert wait_for(note.exists)
    text = note.read_text()
    assert "[done] build it (exit 0" in text and "done-marker" in text


def test_bgjob_reports_failure_exit_code(tmp_path, sock):
    env = env_for(tmp_path, sock)
    subprocess.run(["bash", ROOT / "jobs/bgjob.sh", "flaky", "bash", "-c", "echo boom; exit 7"],
                   env=env, check=True, capture_output=True)
    note = tmp_path / "notify.txt"
    assert wait_for(note.exists)
    assert "[failed] flaky (exit 7" in note.read_text()


def test_bgjob_stall_watcher_fires_once(tmp_path, sock):
    env = env_for(tmp_path, sock, STALL_SEC="2")
    subprocess.run(["bash", ROOT / "jobs/bgjob.sh", "quiet", "bash", "-c", "echo hi; sleep 6"],
                   env=env, check=True, capture_output=True)
    note = tmp_path / "notify.txt"
    assert wait_for(lambda: note.exists() and "[stalled] quiet" in note.read_text())
    assert wait_for(lambda: "[done] quiet" in note.read_text(), timeout=20)
    assert note.read_text().count("[stalled]") == 1


def test_notify_file_and_webhook_payload_escaping(tmp_path):
    env = {**os.environ, "NOTIFY_FILE": str(tmp_path / "n.txt")}
    subprocess.run(["bash", ROOT / "jobs/notify.sh", 'quote " and \\ slash', "line1\nline2"],
                   env=env, check=True)
    assert 'quote " and \\ slash' in (tmp_path / "n.txt").read_text()


def test_notify_webhook_gets_thread_id(tmp_path):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    curl = fake_bin / "curl"
    curl.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$@" >"$CURL_OUT"\n')
    curl.chmod(0o755)
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}",
           "CURL_OUT": str(tmp_path / "curl.txt"),
           "NOTIFY_WEBHOOK_URL": "https://example.invalid/hook", "BRIDGE_THREAD_ID": "99"}
    subprocess.run(["bash", ROOT / "jobs/notify.sh", 'a "title"', "body"], env=env, check=True)
    args = (tmp_path / "curl.txt").read_text().splitlines()
    assert "https://example.invalid/hook?thread_id=99" in args
    assert '{"content": "a \\"title\\"\\nbody"}' in args


def test_supervisor_starts_missing_service_and_respects_enabled(tmp_path, sock):
    services = tmp_path / "services"
    services.mkdir()
    (services / "up.service").write_text(
        f"# comment\nsession=atb-up\ncommand=sleep 300\ncwd={tmp_path}\nenabled=1\n")
    (services / "off.service").write_text("session=atb-off\ncommand=sleep 300\nenabled=0\n")
    (services / "bad.service").write_text("session=atb-bad\n")
    env = env_for(tmp_path, sock, SERVICES_DIR=str(services),
                  SUPERVISOR_LOG=str(tmp_path / "sup.log"))

    def run():
        subprocess.run(["bash", ROOT / "supervisor/supervisor.sh"], env=env, check=True)

    run()
    assert has_session(sock, "atb-up")
    assert not has_session(sock, "atb-off") and not has_session(sock, "atb-bad")

    subprocess.run(["tmux", "-L", sock, "kill-session", "-t", "=atb-up"], check=True)
    run()  # next tick brings it back
    assert has_session(sock, "atb-up")
    run()  # and a healthy service is left alone
    log = (tmp_path / "sup.log").read_text()
    assert log.count("started atb-up") == 2
    assert "session and command are required" in log
