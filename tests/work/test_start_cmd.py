"""``jarvis work start``: runs the server and hands the browser a one-time token."""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import socket
import sys
import types

import pytest
import tomlkit
from click.testing import CliRunner

from openjarvis.cli import work_cmd
from openjarvis.core.paths import get_config_path
from openjarvis.work import doctor, start
from openjarvis.work.files import WORK_SETTINGS, env_path

CLAUDE = "sk-ant-TESTSECRET-1"
ACCESS = "access-KEY-SENTINEL"
_ENV_NAMES = (
    "ANTHROPIC_API_KEY",
    "OPENJARVIS_API_KEY",
    "OPENJARVIS_CONFIG",
    "ANTHROPIC_BASE_URL",
    start.BOOTSTRAP_ENV,
    *doctor.PROXY_VARS,
    *doctor.OTHER_PROVIDER_KEYS,
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in _ENV_NAMES:  # set then delete, so the undo removes them
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("OPENJARVIS_HOME", str(home))
    env_path().write_text(f"ANTHROPIC_API_KEY={CLAUDE}\nOPENJARVIS_API_KEY={ACCESS}\n")
    os.chmod(env_path(), 0o600)
    get_config_path().write_text(tomlkit.dumps(WORK_SETTINGS))
    os.chmod(get_config_path(), 0o600)
    index = tmp_path / "static" / "index.html"
    index.parent.mkdir()
    index.write_text("<html></html>")
    monkeypatch.setattr(doctor, "STATIC_INDEX", index)
    stub = types.ModuleType("anthropic")
    monkeypatch.setitem(sys.modules, "anthropic", stub)
    monkeypatch.setattr(
        doctor, "run_checks", functools.partial(doctor.run_checks, which=lambda n: None)
    )
    return home


class FakeChild:
    def __init__(self, exit_code=None):
        self.exit_code = exit_code
        self.terminated = False
        self.killed = False
        self.returncode = exit_code

    def poll(self):
        return self.exit_code

    def wait(self, timeout=None):
        if not self.terminated:
            raise KeyboardInterrupt
        return 0

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class Fakes:
    def __init__(self, child=None, opened=True):
        self.child = child or FakeChild()
        self.opened = opened
        self.argv: list[str] = []
        self.env: dict[str, str] = {}
        self.urls: list[str] = []
        self.probes: list[str] = []

    def popen(self, argv, env=None, **kwargs):
        self.argv, self.env = list(argv), dict(env)
        return self.child

    def opener(self, url):
        self.urls.append(url)
        return self.opened

    def probe(self, url, timeout):
        self.probes.append(url)

        class Resp:
            def close(self):
                pass

        return Resp()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(monkeypatch, fakes, args=()):
    monkeypatch.setattr(
        start,
        "run_start",
        functools.partial(
            start.run_start,
            popen=fakes.popen,
            opener=fakes.opener,
            probe=fakes.probe,
            sleep=lambda s: None,
        ),
    )
    return CliRunner().invoke(work_cmd.work, ["start", *args])


def test_access_key_never_in_url_or_argv(home, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    fakes, port = Fakes(), free_port()
    result = _start(monkeypatch, fakes, ["--port", str(port)])
    assert result.exit_code == 0, result.output
    [url] = fakes.urls
    assert url.startswith(f"http://127.0.0.1:{port}/#ojw=")
    token = url.split("#ojw=", 1)[1]
    assert len(token) >= 40
    assert fakes.argv[-5:] == ["serve", "--host", "127.0.0.1", "--port", str(port)]
    assert fakes.env[start.BOOTSTRAP_ENV] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in fakes.env.values()
    assert f"Open: http://127.0.0.1:{port}/\n" in result.output
    assert token not in result.output
    assert fakes.probes[0] == f"http://127.0.0.1:{port}/health"
    for secret in (ACCESS, CLAUDE):
        assert secret not in url
        assert secret not in " ".join(fakes.argv)
        assert secret not in result.output
        assert secret not in caplog.text
    assert start.BOOTSTRAP_ENV not in os.environ


def test_port_in_use(home, monkeypatch):
    fakes = Fakes()
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        port = busy.getsockname()[1]
        result = _start(monkeypatch, fakes, ["--port", str(port)])
    assert result.exit_code == 1
    assert f"Port {port} is in use" in result.output
    assert f"jarvis work start --port {port + 1}" in result.output
    assert fakes.argv == []


def test_child_exit_before_healthy(home, monkeypatch):
    fakes = Fakes(child=FakeChild(exit_code=1))
    result = _start(monkeypatch, fakes, ["--port", str(free_port())])
    assert result.exit_code == 1
    assert "the server stopped; see the output above" in result.output
    assert fakes.urls == []


def test_health_never_answers(home, monkeypatch):
    fakes = Fakes()

    def down(url, timeout):
        raise OSError("refused")

    fakes.probe = down
    result = _start(monkeypatch, fakes, ["--port", str(free_port())])
    assert result.exit_code == 1
    assert fakes.child.terminated
    assert fakes.urls == []


def test_ctrl_c_stops_server(home, monkeypatch):
    fakes = Fakes()
    result = _start(monkeypatch, fakes, ["--port", str(free_port())])
    assert result.exit_code == 0, result.output
    assert fakes.child.terminated
    assert result.output.rstrip().endswith("Stopped.")


def test_refuses_without_setup(work_off, monkeypatch):
    fakes = Fakes()
    result = _start(monkeypatch, fakes, ["--port", str(free_port())])
    assert result.exit_code == 1
    assert "jarvis work setup" in result.output
    assert fakes.argv == []


def test_start_refuses_on_doctor_fail(home, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    fakes = Fakes()
    result = _start(monkeypatch, fakes, ["--port", str(free_port())])
    assert result.exit_code == 1
    assert "provider" in result.output
    assert "jarvis work doctor" in result.output
    assert fakes.argv == []


def test_start_sees_loose_folder_before_load_config(home, monkeypatch):
    os.chmod(home, 0o755)
    fakes = Fakes()
    result = _start(monkeypatch, fakes, ["--port", str(free_port())])
    assert result.exit_code == 1
    assert "secret files" in result.output
    assert fakes.argv == []


@pytest.mark.parametrize("how", ["--no-browser", "opener-false"])
def test_no_browser_prints_one_time_url(home, monkeypatch, how):
    fakes, port = Fakes(opened=False), free_port()
    args = ["--port", str(port)] + (["--no-browser"] if how == "--no-browser" else [])
    result = _start(monkeypatch, fakes, args)
    assert result.exit_code == 0, result.output
    assert len(fakes.urls) == (0 if how == "--no-browser" else 1)
    line = next(x for x in result.output.splitlines() if "#ojw=" in x)
    assert line.startswith("Open this link within 5 minutes (works once): ")
    assert f"http://127.0.0.1:{port}/#ojw=" in line
    assert ACCESS not in result.output
    assert "Open: " not in result.output


def test_probe_error_stops_server(home, monkeypatch):
    fakes = Fakes()

    def broken(url, timeout):
        raise ValueError("unexpected")

    fakes.probe = broken
    result = _start(monkeypatch, fakes, ["--port", str(free_port())])
    assert isinstance(result.exception, ValueError)
    assert fakes.child.terminated


def test_child_gone_after_health_opens_nothing(home, monkeypatch):
    class DiesAfterProbe(FakeChild):
        def poll(self):  # like Popen, poll sets returncode
            self.returncode = 3 if fakes.probes else None
            return self.returncode

    fakes = Fakes(child=DiesAfterProbe())
    result = _start(monkeypatch, fakes, ["--port", str(free_port())])
    assert result.exit_code == 3
    assert "the server stopped" in result.output
    assert fakes.urls == []
    assert "#ojw=" not in result.output


def test_stop_waits_after_kill():
    calls = []

    class Stuck:
        def terminate(self):
            calls.append("terminate")

        def wait(self, timeout=None):
            calls.append(f"wait {timeout}")
            if timeout:
                raise start.subprocess.TimeoutExpired("serve", timeout)

        def kill(self):
            calls.append("kill")

    start._stop(Stuck())
    assert calls == ["terminate", "wait 10", "kill", "wait None"]
