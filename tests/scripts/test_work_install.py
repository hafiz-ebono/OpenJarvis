"""install.sh and engines.js, driven only by shell shims (no real installs)."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts" / "work_assistant"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _shim(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)


@pytest.fixture
def env(tmp_path):
    repo = tmp_path / "repo"
    (repo / "frontend").mkdir(parents=True)
    (repo / "scripts").mkdir()
    shutil.copytree(SCRIPTS, repo / "scripts" / "work_assistant")
    for f in ("package.json", ".npmrc"):
        shutil.copy(ROOT / "frontend" / f, repo / "frontend" / f)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    log = tmp_path / "log"
    _shim(bin_ / "uv", f'echo "uv $*" >> {log}\n')
    _shim(
        bin_ / "uvx",
        f'echo "uvx VIRTUAL_ENV=$VIRTUAL_ENV $*" >> {log}\n',
    )
    _shim(bin_ / "cargo", "echo cargo 1.0\n")
    # node shim: engines.js runs on the real node, everything else prints a version
    _shim(
        bin_ / "node",
        f'case "$1" in *engines.js) exec {NODE} "$@";; esac\n'
        f'echo "v$(cat {tmp_path}/node_v)"\n',
    )
    _shim(
        bin_ / "npm",
        f'echo "npm cwd=$PWD $*" >> {log}\n'
        f'case "$1" in --version) cat {tmp_path}/npm_v;;\n'
        f"install) p=$3; mkdir -p $p/node_modules/.bin\n"
        f'  printf \'#!/bin/bash\\necho "localnpm $*" >> {log}\\n'
        f'case "$1" in --version) echo 11.19.0;; esac\\n\' > $p/node_modules/.bin/npm\n'
        f"  chmod +x $p/node_modules/.bin/npm;;\nesac\n",
    )
    (tmp_path / "node_v").write_text("22.22.0")
    (tmp_path / "npm_v").write_text("11.19.0")
    return tmp_path


def run(env, *args):
    e = {
        "PATH": f"{env}/bin:/usr/bin:/bin",
        "HOME": str(env),
        "OJW_REPO": str(env / "repo"),
    }
    r = subprocess.run(
        ["bash", str(env / "repo/scripts/work_assistant/install.sh"), *args],
        env=e,
        cwd=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    return r, ((env / "log").read_text() if (env / "log").exists() else "")


@pytest.mark.parametrize(
    "tool,ver,code",
    [
        ("npm", "11.12.1", 1),
        ("npm", "11.19.0", 0),
        ("npm", "12.3.0", 0),
        ("npm", "13.0.0", 1),
        ("node", "25.0.0", 0),
        ("node", "22.21.9", 1),
    ],
)
def test_engines_js_reads_package_json(tool, ver, code):
    r = subprocess.run(
        [NODE, str(SCRIPTS / "engines.js"), tool, ver], capture_output=True, text=True
    )
    assert r.returncode == code
    if tool == "npm":
        assert ">=11.19.0 <13" in r.stdout


def test_old_npm_prints_exact_fix_and_does_not_build(env):
    (env / "npm_v").write_text("11.12.1")
    r, log = run(env)
    assert r.returncode == 1
    assert "npm install --prefix" in r.stdout and "--local-npm" in r.stdout
    assert " ci" not in log and "run build" not in log


def test_local_npm_installs_into_prefix_then_builds(env):
    (env / "npm_v").write_text("11.12.1")
    r, log = run(env, "--local-npm")
    assert r.returncode == 0, r.stdout
    prefix = env / "repo/.work-tools/npm"
    install = [ln for ln in log.splitlines() if ln.startswith("npm cwd=")]
    assert f"install --prefix {prefix} npm@" in install[-1]
    assert "/frontend" not in install[-1].split()[1]
    assert "localnpm ci" in log and "localnpm run build" in log


def test_old_node_skips_web_build(env):
    (env / "node_v").write_text("20.11.0")
    r, log = run(env)
    assert r.returncode == 1
    assert "[fix] Install Node 22.22" in r.stdout
    assert "npm" not in log


def test_idempotent_and_never_touches_config(env):
    for _ in range(2):
        r, _log = run(env)
        assert r.returncode == 0, r.stdout
        assert r.stdout.strip().endswith("Next: uv run jarvis work setup")
    assert not (env / ".openjarvis").exists()


def test_rust_built_with_maturin_in_repo_venv(env):
    repo = env / "repo"
    r, log = run(env)
    assert r.returncode == 0, r.stdout
    assert (
        f"uvx VIRTUAL_ENV={repo}/.venv maturin develop --uv -m "
        f"{repo}/rust/crates/openjarvis-python/Cargo.toml"
    ) in log
    assert "build-extension.sh" not in log
    (env / "log").unlink()
    r, log = run(env, "--skip-rust")
    assert "uvx" not in log


def test_check_installs_nothing(env):
    (env / "repo/.venv").mkdir()
    r, log = run(env, "--check")
    assert r.returncode == 0, r.stdout
    assert "uv sync" not in log and "uvx" not in log and " ci" not in log


def test_npmrc_untouched(env):
    rc = env / "repo/frontend/.npmrc"
    before = rc.read_bytes()
    run(env)
    (env / "npm_v").write_text("11.12.1")
    run(env, "--local-npm")
    assert rc.read_bytes() == before


def test_uv_missing_prints_curl_line(env):
    (env / "bin/uv").unlink()
    r, _ = run(env)
    assert r.returncode == 1
    assert "curl -LsSf https://astral.sh/uv/install.sh | sh" in r.stdout


def test_cargo_missing_continues_and_reports(env):
    (env / "bin/cargo").unlink()
    r, log = run(env)
    assert r.returncode == 1
    assert "[fix] install Rust: https://rustup.rs" in r.stdout
    assert "uvx" not in log and "localnpm" not in log and "run build" in log
    assert "Not finished: Rust extension" in r.stdout


def test_skip_web_makes_no_npm_calls(env):
    r, log = run(env, "--skip-web")
    assert r.returncode == 0, r.stdout
    assert "npm cwd=" not in log


def test_missing_npm_is_reported_not_aborted(env):
    (env / "bin/npm").unlink()
    r, _ = run(env)
    assert r.returncode == 1
    assert "Not finished: npm" in r.stdout


def test_engines_js_bad_range_exits_2(tmp_path):
    (tmp_path / "frontend").mkdir()
    (tmp_path / "scripts/work_assistant").mkdir(parents=True)
    (tmp_path / "frontend/package.json").write_text('{"engines":{"npm":"^11"}}')
    shutil.copy(SCRIPTS / "engines.js", tmp_path / "scripts/work_assistant/engines.js")
    r = subprocess.run(
        [NODE, str(tmp_path / "scripts/work_assistant/engines.js"), "npm", "11.19.0"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 2 and "unsupported range" in r.stderr
