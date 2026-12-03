"""The documented path in one home: setup, then doctor, then start."""

from __future__ import annotations

import functools
import os
import subprocess
import sys
import types

from click.testing import CliRunner

from openjarvis.cli import work_cmd
from openjarvis.work import doctor, start
from openjarvis.work import setup as setup_mod
from openjarvis.work.setup import Testers
from openjarvis.work.sources import SourceResult

CLAUDE = "sk-ant-TESTSECRET-1"
ALL_OFF = "n\n" * 6  # mail, trello, gdrive, folders, repos, claude_sessions


class _Child:
    returncode = None
    terminated = False

    def poll(self):
        return None

    def wait(self, timeout=None):
        if not self.terminated:
            raise KeyboardInterrupt
        return 0

    def terminate(self):
        self.terminated = True

    def kill(self):
        pass


class _Resp:
    def close(self):
        pass


def _which(name):
    return f"/fake/bin/{name}"


def _run(argv, **kwargs):
    if argv[-1] == "--version":
        out = "v25.0.0" if argv[0].endswith("node") else "11.19.0"
        return subprocess.CompletedProcess(argv, 0, stdout=out + "\n", stderr="")
    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


def test_setup_then_doctor_then_start(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path / "home"))
    for name in ("OPENJARVIS_CONFIG", "ANTHROPIC_API_KEY", "OPENJARVIS_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    index = tmp_path / "static" / "index.html"
    index.parent.mkdir()
    index.write_text("<html></html>")
    monkeypatch.setattr(doctor, "STATIC_INDEX", index)
    monkeypatch.setitem(sys.modules, "anthropic", types.ModuleType("anthropic"))
    off = SourceResult("x", True, "skipped")
    testers = Testers(
        lambda *a: (True, "ok"), lambda *a: off, lambda *a: off,
        lambda *a, **k: off, lambda: off,
    )  # fmt: skip
    orig_setup = setup_mod.run_setup
    monkeypatch.setattr(
        setup_mod, "run_setup", lambda **kw: orig_setup(**kw, testers=testers)
    )
    monkeypatch.setattr(
        doctor,
        "run_checks",
        functools.partial(doctor.run_checks, which=_which, run=_run),
    )
    urls: list[str] = []
    child = _Child()
    monkeypatch.setattr(
        start,
        "run_start",
        functools.partial(
            start.run_start,
            popen=lambda argv, env=None, **kw: child,
            opener=lambda url: urls.append(url) or True,
            probe=lambda url, timeout: _Resp(),
            sleep=lambda s: None,
        ),
    )
    runner = CliRunner()
    out = ""
    for args, text in (
        (["setup"], f"{CLAUDE}\n{ALL_OFF}"),
        (["doctor"], None),
        (["start", "--no-browser"], None),
    ):
        result = runner.invoke(work_cmd.work, args, input=text)
        assert result.exit_code == 0, result.output
        out += result.output
    assert "Safe to use." in out
    access = (tmp_path / "home" / "env").read_text()
    access = [x for x in access.splitlines() if x.startswith("OPENJARVIS_API_KEY")][0]
    assert CLAUDE not in out
    assert access.split("=", 1)[1] not in out
    assert out.count("#ojw=") == 1  # --no-browser prints the one-time link only
    assert not urls  # and does not open one
    assert start.BOOTSTRAP_ENV not in os.environ
