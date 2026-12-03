"""``jarvis work doctor``: says what is wrong, never prints a secret."""

from __future__ import annotations

import functools
import json
import logging
import os
import subprocess
import sys
import types

import pytest
import tomlkit
from click.testing import CliRunner

from openjarvis.cli import work_cmd
from openjarvis.core.paths import get_config_path
from openjarvis.work import doctor, sources
from openjarvis.work.files import WORK_SETTINGS, env_path

CLAUDE = "sk-ant-TESTSECRET-1"
ACCESS = "access-KEY-SENTINEL"
SHELL_CLAUDE = "sk-ant-SHELL-SENTINEL"
TRELLO_KEY = "trello-KEY-SENTINEL"
TRELLO_TOKEN = "trello-TOKEN-SENTINEL"
IMAP_PW = "imap-PASSWORD-SENTINEL"
OPENAI = "openai-KEY-SENTINEL"
SECRETS = (CLAUDE, ACCESS, SHELL_CLAUDE, TRELLO_KEY, TRELLO_TOKEN, IMAP_PW, OPENAI)

# Names the work group's load_work_env may put in os.environ; reset per test.
_ENV_NAMES = (
    "ANTHROPIC_API_KEY",
    "OPENJARVIS_API_KEY",
    "TRELLO_API_KEY",
    "TRELLO_TOKEN",
    "ANTHROPIC_BASE_URL",
    "OPENJARVIS_CONFIG",
    *doctor.PROXY_VARS,
    *doctor.OTHER_PROVIDER_KEYS,
)


class FakeClaude:
    calls: list[dict] = []
    inits: list[dict] = []
    fail = False

    def __init__(self, **kwargs):
        FakeClaude.inits.append(kwargs)
        self.messages = self

    def create(self, **kwargs):
        FakeClaude.calls.append(kwargs)
        if FakeClaude.fail:
            raise FakeAPIError(f"bad key {CLAUDE}")
        return object()


class FakeAPIError(Exception):
    pass


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in _ENV_NAMES:  # set then delete, so the undo removes them
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("OPENJARVIS_HOME", str(home))
    env_path().write_text(
        f"ANTHROPIC_API_KEY={CLAUDE}\nOPENJARVIS_API_KEY={ACCESS}\n"
        f"TRELLO_API_KEY={TRELLO_KEY}\nTRELLO_TOKEN={TRELLO_TOKEN}\n"
    )
    os.chmod(env_path(), 0o600)
    get_config_path().write_text(tomlkit.dumps(WORK_SETTINGS))
    os.chmod(get_config_path(), 0o600)
    index = tmp_path / "static" / "index.html"
    index.parent.mkdir()
    index.write_text("<html></html>")
    monkeypatch.setattr(doctor, "STATIC_INDEX", index)
    stub = types.ModuleType("anthropic")
    stub.Anthropic = FakeClaude
    stub.AnthropicError = FakeAPIError
    monkeypatch.setitem(sys.modules, "anthropic", stub)
    FakeClaude.calls = []
    FakeClaude.inits = []
    FakeClaude.fail = False
    return home


def fake_tools(node="v25.0.0", npm="11.19.0", missing=()):
    calls: list[list[str]] = []

    def which(name):
        return None if name in missing else f"/fake/bin/{name}"

    def run(argv, **kwargs):
        calls.append(list(argv))
        assert kwargs.get("timeout") == 5
        if argv[-1] == "--version":
            out = node if argv[0].endswith("node") else npm
            return subprocess.CompletedProcess(argv, 0, stdout=out + "\n", stderr="")
        kind, version = argv[2], argv[3]
        v = tuple(int(x) for x in version.lstrip("v").split("."))
        ok = v >= (22, 22) if kind == "node" else (11, 19) <= v < (13,)
        return subprocess.CompletedProcess(argv, 0 if ok else 1, stdout="", stderr="")

    return which, run, calls


def _doctor(monkeypatch, args=(), **tools):
    which, run, _ = fake_tools(**tools)
    monkeypatch.setattr(
        doctor, "run_checks", functools.partial(doctor.run_checks, which=which, run=run)
    )
    return CliRunner().invoke(work_cmd.work, ["doctor", *args])


def _line(output, name):
    for line in output.splitlines():
        status, _, rest = line.partition("  ")
        if rest.startswith(f"{name}:"):
            return status
    raise AssertionError(f"no {name} line in:\n{output}")


def _clean(result, caplog):
    for secret in SECRETS:
        assert secret not in result.output
        assert secret not in caplog.text


def test_all_good_exit_0(home, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    result = _doctor(monkeypatch)
    assert result.exit_code == 0, result.output
    assert result.output.rstrip().endswith("Safe to use.")
    assert "FAIL" not in result.output
    for name in ("work mode", "env file", "Claude key", "node", "npm", "web build"):
        assert _line(result.output, name) == "PASS"
    assert FakeClaude.calls == []
    _clean(result, caplog)


def test_doctor_never_prints_secrets(home, monkeypatch, caplog):
    from openjarvis.connectors.imap import IMAPConnector

    caplog.set_level(logging.DEBUG)
    (home / "work-sources.toml").write_text('mail = "read"\ntrello = "read"\n')
    os.chmod(home / "work-sources.toml", 0o600)
    sources.reconcile_config()  # as start or setup leaves it
    (home / "connectors").mkdir(mode=0o700)
    imap = home / "connectors" / "imap.json"
    imap.write_text(
        json.dumps(
            {
                "email": "me@example.invalid",
                "password": IMAP_PW,
                "imap_host": "imap.example.invalid",
                "validated": True,
            }
        )
    )
    os.chmod(imap, 0o600)
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI)
    monkeypatch.setenv("ANTHROPIC_API_KEY", SHELL_CLAUDE)
    seen: list[str] = []

    def ok_open(self, email, password, host, port, security):
        seen.append(password)

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(IMAPConnector, "_open_authenticated_imap", ok_open)
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: Resp())
    result = _doctor(monkeypatch)
    assert result.exit_code == 1
    _clean(result, caplog)
    monkeypatch.delenv("OPENAI_API_KEY")
    FakeClaude.fail = True  # the error text holds the key
    live = _doctor(monkeypatch, ["--live"])
    assert seen == [IMAP_PW]
    assert _line(live.output, "mail source") == "PASS"
    assert _line(live.output, "trello source") == "PASS"
    assert _line(live.output, "Claude live") == "FAIL"
    _clean(live, caplog)


def _set(name, value):
    return lambda home, mp: mp.setenv(name, value)


def _chmod(rel, text=""):
    def apply(home, mp):
        path = home / rel
        path.parent.mkdir(exist_ok=True)
        if not path.exists():
            path.write_text(text)
        os.chmod(path, 0o644)

    return apply


def _config(table, key, value):
    def apply(home, mp):
        doc = tomlkit.parse(get_config_path().read_text())
        doc.setdefault(table, tomlkit.table())[key] = value
        get_config_path().write_text(tomlkit.dumps(doc))

    return apply


def _elsewhere(home, mp):
    other = home.parent / "other.toml"
    other.write_text(get_config_path().read_text())
    os.chmod(other, 0o600)
    mp.setenv("OPENJARVIS_CONFIG", str(other))


def _drop_env(name):
    def apply(home, mp):
        text = env_path().read_text().splitlines(keepends=True)
        env_path().write_text("".join(t for t in text if not t.startswith(name)))

    return apply


@pytest.mark.parametrize(
    ("change", "check"),
    [
        (_set("ANTHROPIC_BASE_URL", "http://127.0.0.1:9"), "provider"),
        (_set("HTTPS_PROXY", "http://127.0.0.1:9"), "provider"),
        (_set("OPENAI_API_KEY", OPENAI), "other provider keys"),
        (_config("analytics", "enabled", True), "analytics"),
        (_config("server", "host", "0.0.0.0"), "server host"),
        (_chmod("env"), "env file"),
        (_chmod("config.toml"), "config file"),
        (_chmod("config.toml.bak-20261202-000000", "x = 1\n"), "secret files"),
        (_chmod("work-sources.toml", 'mail = "off"\n'), "secret files"),
        (_chmod("connectors/imap.json", "{}"), "secret files"),
        (lambda home, mp: os.chmod(home, 0o755), "secret files"),
        (_elsewhere, "config path"),
        (_drop_env("ANTHROPIC_API_KEY"), "Claude key"),
        (_drop_env("OPENJARVIS_API_KEY"), "access key"),
    ],
)
def test_blockers_fail(home, monkeypatch, caplog, change, check):
    caplog.set_level(logging.DEBUG)
    change(home, monkeypatch)
    result = _doctor(monkeypatch)
    assert result.exit_code == 1, result.output
    assert _line(result.output, check) == "FAIL"
    verdict = [x for x in result.output.splitlines() if x.startswith("Not safe")]
    assert verdict and check in verdict[0]
    _clean(result, caplog)


def test_loose_folder_fails(home, monkeypatch):
    # load_config makes the folder 0700 itself, so check after loading it.
    from openjarvis.core.config import load_config

    which, run, _ = fake_tools()
    config = load_config()
    os.chmod(home, 0o755)
    checks = {c.name: c for c in doctor.run_checks(config, which=which, run=run)}
    assert checks["secret files"].status == "FAIL"
    assert str(home) in checks["secret files"].detail
    assert doctor.exit_code(list(checks.values())) == 1


def test_warnings_do_not_fail(home, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    base = WORK_SETTINGS["agent"]["tools"]
    _config("agent", "tools", f"{base},web_search")(home, monkeypatch)
    monkeypatch.setitem(sys.modules, "openjarvis_rust", None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", SHELL_CLAUDE)
    result = _doctor(monkeypatch, npm="11.12.1")
    assert result.exit_code == 0, result.output
    assert _line(result.output, "tools") == "WARN"
    assert "web_search" in result.output
    assert _line(result.output, "npm") == "WARN"
    assert _line(result.output, "Rust extension") == "WARN"
    assert _line(result.output, "shell override") == "WARN"
    assert "Safe to use." in result.output
    _clean(result, caplog)


def test_missing_node_warns(home, monkeypatch):
    result = _doctor(monkeypatch, missing=("node", "npm"))
    assert result.exit_code == 0, result.output
    assert _line(result.output, "node") == "WARN"
    assert _line(result.output, "npm") == "WARN"


def test_doctor_allows_present_only_tools(home, monkeypatch):
    names = "git_status,memory_store,work_task_list,work_task_add,work_task_update"
    _config("agent", "tools", names)(home, monkeypatch)
    result = _doctor(monkeypatch)
    assert _line(result.output, "tools") == "PASS", result.output


def test_tools_override_warns(home, monkeypatch):
    _config("tools", "enabled", "git_status")(home, monkeypatch)
    result = _doctor(monkeypatch)
    assert result.exit_code == 0, result.output
    assert _line(result.output, "tools override") == "WARN"


def test_invalid_work_setting_raises(home, monkeypatch):
    get_config_path().write_text('[work]\nenabled = "yes"\n')
    result = _doctor(monkeypatch)
    assert result.exit_code == 1
    assert "[work] enabled must be true or false" in result.output
    assert "Safe to use" not in result.output


def test_work_mode_off_fails(home, monkeypatch):
    get_config_path().write_text("[work]\nenabled = false\n")
    result = _doctor(monkeypatch)
    assert result.exit_code == 1
    assert _line(result.output, "work mode") == "FAIL"


def test_live_claude_call_is_tiny(home, monkeypatch):
    assert _doctor(monkeypatch).exit_code == 0
    assert FakeClaude.calls == []
    result = _doctor(monkeypatch, ["--live"])
    assert result.exit_code == 0, result.output
    assert len(FakeClaude.calls) == 1
    call = FakeClaude.calls[0]
    assert call["model"] == "claude-sonnet-5-5" and call["max_tokens"] == 1
    init = FakeClaude.inits[0]
    assert init["timeout"] == 10 and init["max_retries"] == 0
    assert _line(result.output, "Claude live") == "PASS"


def test_live_claude_refused_with_base_url(home, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    result = _doctor(monkeypatch, ["--live"])
    assert result.exit_code == 1
    assert FakeClaude.calls == []
    assert _line(result.output, "Claude live") == "FAIL"


def test_live_mail_failure_warns(home, monkeypatch, caplog):
    import imaplib

    from openjarvis.connectors.imap import IMAPConnector

    (home / "work-sources.toml").write_text('mail = "read"\n')
    os.chmod(home / "work-sources.toml", 0o600)
    sources.reconcile_config()  # as start or setup leaves it
    (home / "connectors").mkdir(mode=0o700)
    imap = home / "connectors" / "imap.json"
    imap.write_text(
        json.dumps(
            {"email": "me@example.invalid", "password": IMAP_PW, "validated": True}
        )
    )
    os.chmod(imap, 0o600)

    def denied(self, *a):
        raise imaplib.IMAP4.error("AUTHENTICATIONFAILED " + IMAP_PW)

    monkeypatch.setattr(IMAPConnector, "_open_authenticated_imap", denied)
    result = _doctor(monkeypatch, ["--live"])
    assert result.exit_code == 0, result.output
    assert _line(result.output, "mail source") == "WARN"
    assert "login failed" in result.output
    _clean(result, caplog)


def test_updates_check_warns_unless_off(home, monkeypatch):
    result = _doctor(monkeypatch)
    assert _line(result.output, "update check") == "PASS"
    doc = tomlkit.parse(get_config_path().read_text())
    del doc["updates"]
    get_config_path().write_text(tomlkit.dumps(doc))
    result = _doctor(monkeypatch)
    assert result.exit_code == 0, result.output
    assert _line(result.output, "update check") == "WARN"


def test_help_says_what_doctor_changes(home):
    result = CliRunner().invoke(work_cmd.work, ["doctor", "--help"])
    assert "loading the config makes its folder owner-only" in result.output
    assert "changes nothing" not in result.output


def test_proxy_skips_live_source_tests(home, monkeypatch):
    (home / "work-sources.toml").write_text('trello = "read"\n')
    os.chmod(home / "work-sources.toml", 0o600)
    sources.reconcile_config()  # as start or setup leaves it
    opened: list = []
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda req, timeout: opened.append(req)
    )
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    result = _doctor(monkeypatch, ["--live"])
    assert opened == [] and FakeClaude.calls == []
    assert _line(result.output, "live source tests") == "WARN"
    assert "HTTPS_PROXY" in result.output
    assert _line(result.output, "trello source") == "PASS"  # offline check only


def test_symlinked_env_not_used_for_live(home, monkeypatch, caplog):
    real = home.parent / "real-env"
    real.write_text(env_path().read_text())
    os.chmod(real, 0o600)
    env_path().unlink()
    env_path().symlink_to(real)
    result = _doctor(monkeypatch, ["--live"])
    assert result.exit_code == 1
    assert FakeClaude.calls == []
    assert _line(result.output, "env file") == "FAIL"
    assert _line(result.output, "Claude live") == "FAIL"
    _clean(result, caplog)


def test_unreadable_env_reported_once(home, monkeypatch):
    os.chmod(env_path(), 0)
    try:
        result = _doctor(monkeypatch)
    finally:
        os.chmod(env_path(), 0o600)
    assert result.exit_code == 1
    lines = [x for x in result.output.splitlines() if "  env file:" in x]
    assert len(lines) == 1 and lines[0].startswith("FAIL")


def test_malformed_toml_is_a_message(home, monkeypatch):
    get_config_path().write_text("[[[\n")
    result = _doctor(monkeypatch)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert "not valid TOML" in result.output
