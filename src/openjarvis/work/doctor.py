"""``jarvis work doctor``: what is wrong with the work setup, without secrets.

Reports only (loading the config makes its folder owner-only): never fixes
a file, never prints a value from the env file or the shell (names only).
``WorkModeError`` is not caught: an invalid setting stops doctor with its own
message.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import stat
import subprocess
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import tomllib

import openjarvis
from openjarvis.core.paths import get_config_dir, get_config_path
from openjarvis.work import sources as src
from openjarvis.work.files import WORK_SETTINGS, config_target, env_path, read_env
from openjarvis.work.free_list import (
    FREE_BUILTINS,
    FREE_WHEN_USER_PRESENT,
    TRELLO_READ_TOOLS,
)
from openjarvis.work.policy import google_scope_is_read_only, work_mode

STATIC_INDEX = Path(openjarvis.__file__).parent / "server" / "static" / "index.html"
ENGINES_JS = Path(__file__).parents[3] / "scripts" / "work_assistant" / "engines.js"
PROXY_VARS = tuple(
    n for v in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY") for n in (v, v.lower())
)
OTHER_PROVIDER_KEYS = (
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "OPENROUTER_API_KEY",
    "NVIDIA_API_KEY",
    "GROQ_API_KEY",
    "MISTRAL_API_KEY",
    "TOGETHER_API_KEY",
)
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_SETUP = "run: uv run jarvis work setup"
_INSTALL = "run: ./scripts/work_assistant/install.sh"


@dataclass(frozen=True)
class Check:
    name: str
    status: Literal["PASS", "WARN", "FAIL"]
    detail: str  # never holds a secret


def _loose(path: Path) -> bool:
    return bool(stat.S_IMODE(os.stat(path).st_mode) & 0o077)


def _owner_only(name: str, path: Path) -> Check:
    if path.is_symlink():
        return Check(name, "FAIL", f"{path} is a symbolic link; {_SETUP}")
    try:
        loose = _loose(path)
    except FileNotFoundError:
        return Check(name, "FAIL", f"{path} is missing; {_SETUP}")
    if loose:
        return Check(name, "FAIL", f"{path} is readable by others; chmod 600 {path}")
    return Check(name, "PASS", f"{path} is owner-only.")


def _tool_version(tool: str, which, run) -> Check:
    exe = which(tool)
    if not exe:
        return Check(tool, "WARN", f"{tool} not found; {_INSTALL}")
    try:
        version = run(
            [exe, "--version"], capture_output=True, text=True, timeout=5
        ).stdout.strip()
        if not ENGINES_JS.is_file():
            return Check(tool, "WARN", f"{version}; cannot check the required range.")
        in_range = run(
            [which("node") or "node", str(ENGINES_JS), tool, version],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return Check(tool, "WARN", f"could not run {tool}.")
    if in_range.returncode != 0:
        return Check(
            tool, "WARN", f"{version} is outside frontend/package.json engines."
        )
    return Check(tool, "PASS", version)


def _routed() -> list[str]:
    """Set variables that would send Claude traffic somewhere else (names only)."""
    return [n for n in ("ANTHROPIC_BASE_URL", *PROXY_VARS) if os.environ.get(n)]


def _claude_live(key: str, env_linked: bool) -> Check:
    name = "Claude live"
    # ponytail: proxies refused too; the client would send the key through them.
    if routed := _routed():
        return Check(name, "FAIL", f"refused while {', '.join(routed)} is set.")
    if env_linked:
        return Check(name, "FAIL", "refused: the env file is a symbolic link.")
    if not key:
        return Check(name, "FAIL", "no Claude key to test.")
    try:
        import anthropic
    except ImportError:
        return Check(name, "FAIL", "anthropic package missing.")
    try:
        anthropic.Anthropic(api_key=key, timeout=10, max_retries=0).messages.create(
            model=WORK_SETTINGS["intelligence"]["default_model"],
            max_tokens=1,
            messages=[{"role": "user", "content": "ping"}],
        )
    except anthropic.AnthropicError as exc:  # text never shown: it may echo input
        code = getattr(exc, "status_code", None)
        detail = f"HTTP {code}" if code else type(exc).__name__
        return Check(name, "FAIL", f"Claude call failed ({detail}).")
    return Check(name, "PASS", "one tiny Claude call worked.")


def _indexed_sources() -> list[str] | None:
    """``source`` names in the default knowledge index, read-only; ``None`` if
    it cannot be read. Never creates or changes the index."""
    from openjarvis.core import config as core_config

    path = core_config.DEFAULT_CONFIG_DIR / "knowledge.db"
    if not path.exists():
        return []
    try:
        uri = f"{path.as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
            rows = conn.execute(
                "SELECT DISTINCT source FROM knowledge_chunks "
                "WHERE source IS NOT NULL AND source != ''"
            ).fetchall()
    except sqlite3.Error:
        return None
    return [r[0] for r in rows]


def _google_sign_in() -> Check | None:
    """WARN when a saved Google sign-in has no recorded scope or a broad one."""
    from openjarvis.connectors.oauth import OAUTH_PROVIDERS

    folder = get_config_dir() / "connectors"
    found = broad = False
    for filename in OAUTH_PROVIDERS["google"].credential_files:
        path = folder / filename
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            broad = found = True  # cannot tell what it allows
            continue
        if not isinstance(data, dict):
            continue
        if not any(data.get(k) for k in ("access_token", "refresh_token", "token")):
            continue  # client id and secret only: no sign-in
        found = True
        scopes = str(data.get("scope") or "").split()
        if not scopes or not all(google_scope_is_read_only(s) for s in scopes):
            broad = True
    if broad:
        return Check(
            "google sign-in",
            "WARN",
            "reconnect Google (uv run jarvis work setup): "
            "the saved sign-in may allow changes",
        )
    return Check("google sign-in", "PASS", "read-only.") if found else None


def folder_loose() -> bool:
    """Whether the config folder is open to others. Call before ``load_config``,
    which makes the folder 0700 itself and would hide the problem."""
    folder = get_config_dir()
    return folder.is_dir() and _loose(folder)


def run_checks(
    config: Any,
    *,
    live: bool = False,
    which=shutil.which,
    run=subprocess.run,
    folder_was_loose: bool = False,
) -> list[Check]:
    checks: list[Check] = []
    add = checks.append

    # Not caught: an invalid [work] setting stops doctor with its message.
    if work_mode(config):
        add(Check("work mode", "PASS", "on."))
    else:
        add(Check("work mode", "FAIL", f"off; {_SETUP}"))

    target = config_target()
    add(_owner_only("config file", target))
    try:
        with open(target, "rb") as fh:
            updates = tomllib.load(fh).get("updates", {})
    except FileNotFoundError:
        updates = {}
    if isinstance(updates, dict) and updates.get("auto_update") is False:
        add(Check("update check", "PASS", "off."))
    else:
        add(Check("update check", "WARN", "set [updates] auto_update = false"))

    env_file = env_path()
    env_linked = env_file.is_symlink()
    env_check = _owner_only("env file", env_file)
    saved: dict[str, str] = {}
    if not env_linked:  # a linked env file is never read
        try:
            saved = read_env(env_file)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            env_check = Check("env file", "FAIL", f"{env_file} cannot be read.")
    add(env_check)

    def where(var: str) -> str:
        if saved.get(var):
            return f"in the env file as {var}"
        return f"set in the shell as {var}" if os.environ.get(var) else ""

    claude_key = os.environ.get("ANTHROPIC_API_KEY") or saved.get(
        "ANTHROPIC_API_KEY", ""
    )
    claude_at = where("ANTHROPIC_API_KEY")
    add(
        Check("Claude key", "PASS", claude_at + ".")
        if claude_at
        else Check("Claude key", "FAIL", f"missing; {_SETUP}")
    )
    try:
        import anthropic  # noqa: F401
    except ImportError:
        add(Check("anthropic package", "FAIL", f"not installed; {_INSTALL}"))
    else:
        add(Check("anthropic package", "PASS", "installed."))
    if live:
        add(_claude_live(claude_key, env_linked))

    access_at = where("OPENJARVIS_API_KEY")
    add(
        Check("access key", "PASS", access_at + ".")
        if access_at
        else Check("access key", "FAIL", f"missing; {_SETUP}")
    )

    add(_tool_version("node", which, run))
    add(_tool_version("npm", which, run))
    if STATIC_INDEX.is_file():
        add(Check("web build", "PASS", "built."))
    else:
        add(Check("web build", "FAIL", f"missing; {_INSTALL}"))
    try:
        import openjarvis_rust  # noqa: F401
    except ImportError:
        add(Check("Rust extension", "WARN", f"not built; {_INSTALL}"))
    else:
        add(Check("Rust extension", "PASS", "built."))

    live_sources = live
    if live and (routed := _routed()):
        live_sources = False
        add(
            Check(
                "live source tests",
                "WARN",
                f"skipped while {', '.join(routed)} is set.",
            )
        )
    # A bad sources file raises WorkModeError; [] with work mode off.
    health = src.source_health(config, live=live_sources)
    for h in health:
        ok = h.state in ("off", "ok")
        add(Check(f"{h.name} source", "PASS" if ok else "WARN", h.detail))
    if src.config_drift():
        add(Check("tool config", "FAIL", src.DRIFT))
    elif health:
        add(Check("tool config", "PASS", "matches work sources."))
    off = [h.name for h in health if h.mode == "off" and h.name in src.INDEX_SOURCES]
    indexed = _indexed_sources() if health else []
    if indexed is None:
        add(Check("indexed off source", "WARN", "index could not be read"))
    for name in off if indexed else ():
        if set(indexed) & set(src.INDEX_SOURCES[name]):
            add(
                Check(
                    "indexed off source",
                    "FAIL",
                    f"{name}; run uv run jarvis work start or "
                    f"uv run jarvis work sources {name} off",
                )
            )
    work_ids = {n for ids in src.INDEX_SOURCES.values() for n in ids}
    others = sorted(set(indexed or ()) - work_ids - {src.UPLOAD_SOURCE})
    if others:
        add(
            Check(
                "other indexed sources",
                "WARN",
                f"{', '.join(others)}; not searched in work mode",
            )
        )
    google = _google_sign_in()
    if google:
        add(google)

    if importlib.util.find_spec("faster_whisper") is None:
        add(Check("speech", "WARN", f"faster-whisper not installed; {_INSTALL}"))
    else:
        add(Check("speech", "PASS", "faster-whisper installed."))

    agent_tools = [t.strip() for t in config.agent.tools.split(",") if t.strip()]
    override = [t.strip() for t in config.tools.enabled.split(",") if t.strip()]
    free = FREE_BUILTINS.keys() | FREE_WHEN_USER_PRESENT.keys() | TRELLO_READ_TOOLS
    extra = sorted({t for t in agent_tools + override if t not in free})
    if extra:
        add(Check("tools", "WARN", f"ask for approval: {', '.join(extra)}"))
    else:
        add(Check("tools", "PASS", "read-only tools only."))

    if routed := _routed():
        add(Check("provider", "FAIL", f"unset {', '.join(routed)}"))
    else:
        add(Check("provider", "PASS", "direct to Anthropic."))
    others = [n for n in OTHER_PROVIDER_KEYS if os.environ.get(n)]
    if others:
        add(Check("other provider keys", "FAIL", f"unset {', '.join(others)}"))
    else:
        add(Check("other provider keys", "PASS", "none set."))
    if config.analytics.enabled:
        add(Check("analytics", "FAIL", "set [analytics] enabled = false"))
    else:
        add(Check("analytics", "PASS", "off."))
    if config.server.host in _LOOPBACK:
        add(Check("server host", "PASS", config.server.host))
    else:
        add(Check("server host", "FAIL", 'set [server] host = "127.0.0.1"'))
    if override:
        add(Check("tools override", "WARN", "[tools] enabled overrides [agent] tools"))

    custom = os.environ.get("OPENJARVIS_CONFIG")
    if custom and Path(custom).expanduser().resolve() != get_config_path().resolve():
        add(
            Check(
                "config path",
                "FAIL",
                f"OPENJARVIS_CONFIG differs from {get_config_path()}, "
                "which the server reads.",
            )
        )
    else:
        add(Check("config path", "PASS", str(get_config_path())))

    folder = get_config_dir()
    files = [
        *folder.glob("config.toml.bak-*"),
        *config_target().parent.glob(f"{config_target().name}.bak-*"),
        src.sources_path(),
        *(folder / "connectors").glob("*.json"),
    ]
    loose = [str(folder)] if folder_was_loose or folder_loose() else []
    loose += sorted({str(p) for p in files if p.exists() and _loose(p)})
    if loose:
        add(
            Check(
                "secret files",
                "FAIL",
                "readable by others (chmod 700 the folder, 600 files; loading "
                "the config makes the folder 0700): " + ", ".join(loose),
            )
        )
    else:
        add(Check("secret files", "PASS", "owner-only."))

    differ = [
        n
        for n in ("ANTHROPIC_API_KEY", "OPENJARVIS_API_KEY")
        if os.environ.get(n) and saved.get(n) and os.environ[n] != saved[n]
    ]
    if differ:
        add(
            Check(
                "shell override",
                "WARN",
                f"shell value overrides the env file: {', '.join(differ)}",
            )
        )
    return checks


def exit_code(checks: list[Check]) -> int:
    return 1 if any(c.status == "FAIL" for c in checks) else 0


__all__ = ["Check", "exit_code", "folder_loose", "run_checks"]
