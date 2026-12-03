"""All work-mode decisions. Imported from low-level modules: keep imports light."""

from __future__ import annotations

import functools
import hashlib
import logging
import os
import re
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen

import click
import tomllib

from openjarvis.core.paths import get_config_dir, get_config_path
from openjarvis.core.registry import EngineRegistry

logger = logging.getLogger(__name__)
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
LOCAL_STT = "faster-whisper"  # the only speech backends work mode allows
LOCAL_TTS = "kokoro"


class WorkModeError(click.ClickException):
    """Work mode forbids the action, or its setting cannot be trusted."""


def work_mode(config: Any = None) -> bool:
    """Whether work mode is on. Only a missing default file or setting means off.

    Raises :class:`WorkModeError` rather than guessing when a file named by
    ``OPENJARVIS_CONFIG`` or an explicit path is missing, when the file cannot be
    read or parsed or is a dangling symlink, or when the setting is mistyped.
    """
    return _work_section(config).get("enabled", False)


def _work_section(config: Any = None) -> dict:
    """The validated ``[work]`` table; ``{}`` only when the default file is missing."""
    env = os.environ.get("OPENJARVIS_CONFIG")
    path = getattr(config, "_config_path", None)
    if not isinstance(path, Path):
        # Unresolved on purpose: resolving would hide that it is a symlink.
        path = Path(env).expanduser() if env else get_config_path()
    try:
        return _read_section(path)
    except FileNotFoundError as exc:
        # The path as it was given, set by ``load_config``.
        link = getattr(config, "_config_link", None)
        if (
            isinstance(link, Path)
            or path != get_config_path()
            or path.is_symlink()
            or (env and path.resolve() == Path(env).expanduser().resolve())
        ):
            name = link if isinstance(link, Path) else path.absolute()
            raise WorkModeError(
                f"Cannot read the work-mode setting: {name} does not exist "
                "or is a link to a missing file"
            ) from exc
        return {}


def refuse_to_drop_work_mode(path: Path) -> None:
    """Refuse to overwrite a config file if that could turn work mode off.

    Judges *path*, the file about to be replaced, not ``OPENJARVIS_CONFIG``.
    """
    if not os.path.lexists(path):
        return
    try:
        if not _read_setting(path):
            return
        reason = f"Work mode is on in {path}"
    except FileNotFoundError:
        reason = f"{path} is a link to a missing file"
    except WorkModeError as exc:
        reason = exc.message
    raise WorkModeError(
        f"{reason}. Overwriting that file could turn work mode off, so it was "
        "left unchanged. Remove the [work] section from it first."
    )


def _read_setting(path: Path) -> bool:
    """The setting in *path*; ``FileNotFoundError`` is left to the caller."""
    return _read_section(path).get("enabled", False)


def _read_section(path: Path) -> dict:
    """The validated ``[work]`` table in *path* (``FileNotFoundError`` passes)."""
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:  # ValueError: bad TOML or bad UTF-8
        raise WorkModeError(
            f"Cannot read the work-mode setting in {path}: {exc}"
        ) from exc
    for key in data:
        if key != "work" and key.strip().lower() == "work":
            raise WorkModeError(
                f"Invalid work-mode setting in {path}: write [work], not [{key}]"
            )
    section = data.get("work", {})
    if not isinstance(section, dict) or set(section) - {"enabled", "reply_senders"}:
        raise WorkModeError(
            f"Invalid work-mode setting in {path}: "
            "[work] must be a table whose only keys are enabled and reply_senders"
        )
    if not isinstance(section.get("enabled", False), bool):
        raise WorkModeError(
            f"Invalid work-mode setting in {path}: [work] enabled must be true or false"
        )
    senders = section.get("reply_senders", [])
    if not isinstance(senders, list) or not all(isinstance(x, str) for x in senders):
        raise WorkModeError(
            f"Invalid work-mode setting in {path}: [work] reply_senders must be "
            'a list of "<channel>:<sender id>" strings'
        )
    return section


def require_cloud_model(model: str) -> None:
    """In work mode the cloud engine takes Claude models only."""
    if work_mode() and not model.startswith("claude-"):
        raise WorkModeError(
            "Work mode: only Claude models can be used with the cloud engine "
            f"for now; refused '{model}'."
        )


def refusal_response(exc: WorkModeError) -> Any:
    """An OpenAI-style HTTP 400 for a refused request (no stack trace logged)."""
    from fastapi.responses import JSONResponse

    error = {"message": str(exc), "type": "invalid_request_error", "code": "work_mode"}
    return JSONResponse({"error": error}, status_code=400)


_GOOGLE_AUTH = "https://www.googleapis.com/auth/"
# userinfo.* are how Google echoes "email"/"profile" in a token's granted scope.
GOOGLE_READ_SCOPES_OK = frozenset(
    ("openid", "email", "profile")
    + (_GOOGLE_AUTH + "userinfo.email", _GOOGLE_AUTH + "userinfo.profile")
)
_GOOGLE_TO_READ = {
    _GOOGLE_AUTH + "calendar": _GOOGLE_AUTH + "calendar.readonly",
    _GOOGLE_AUTH + "gmail.modify": _GOOGLE_AUTH + "gmail.readonly",
}


def google_scope_is_read_only(scope: str) -> bool:
    """Whether a Google *scope* grants no changes (an allowlist)."""
    return scope in GOOGLE_READ_SCOPES_OK or bool(
        re.fullmatch(re.escape(_GOOGLE_AUTH) + r"[a-z0-9_.]+\.readonly", scope)
    )


def consent_scopes(provider: str, scopes: Sequence[str]) -> list[str]:
    """The scopes to ask for: read-only Google ones in work mode, else unchanged."""
    if provider != "google" or not work_mode():
        return list(scopes)
    mapped = (_GOOGLE_TO_READ.get(s, s) for s in scopes)
    return list(dict.fromkeys(s for s in mapped if google_scope_is_read_only(s)))


def refuse_in_work_mode(
    feature: str, reason: str = "calls AI providers directly"
) -> None:
    """Refuse a feature work mode does not allow (by default: one that builds its
    own provider client, bypassing the engines)."""
    if work_mode():
        raise WorkModeError(
            f"Work mode: '{feature}' {reason} and is not available yet."
        )


def prepare_server(config: Any) -> None:
    """In work mode: load the work env file, refuse a tool config that does not
    match the work sources, and insist on a server API key."""
    if not work_mode(config):
        return
    from openjarvis.recipes.work_status import load_work_env  # heavy import

    load_work_env()
    if not _server_key_set():
        raise WorkModeError(
            "Work mode: no access key (OPENJARVIS_API_KEY) in the env file. "
            "Run: uv run jarvis work setup"
        )
    from openjarvis.work.sources import DRIFT, config_drift  # sources imports us

    if config_drift():
        raise WorkModeError(DRIFT)


def _server_key_set() -> bool:
    if os.environ.get("OPENJARVIS_API_KEY"):
        return True
    try:
        # The same file ``serve`` reads the key from, not OPENJARVIS_CONFIG.
        with open(get_config_dir() / "config.toml", "rb") as fh:
            return bool(tomllib.load(fh)["server"]["auth"]["api_key"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def require_local_ollama_host(host: str) -> None:
    """In work mode Ollama must run on this machine."""
    if work_mode():
        name = urlsplit(host).hostname
        if name not in _LOOPBACK_HOSTS:
            raise WorkModeError(
                f"Work mode: Ollama host '{name or host}' is not on this machine. "
                "Use a URL such as http://127.0.0.1:11434. Nothing was sent."
            )


def _is_ollama_cloud_model(model: str) -> bool:
    name = model.strip().lower().removesuffix(":latest")
    return name.endswith(("-cloud", ":cloud"))


def require_local_ollama_model(model: str) -> None:
    """In work mode refuse models Ollama runs on its own cloud."""
    if work_mode() and _is_ollama_cloud_model(model):
        raise WorkModeError(
            f"Work mode: '{model}' is an Ollama cloud model, so it would leave "
            "this machine. Nothing was sent."
        )


def local_ollama_models(models: list[str]) -> list[str]:
    """The models work mode lets Ollama offer."""
    if not work_mode():
        return models
    return [m for m in models if not _is_ollama_cloud_model(m)]


def local_httpx_options() -> dict[str, Any]:
    """``httpx`` options for clients of local model services.

    Work mode ignores proxy variables: a proxy would carry loopback traffic away.
    """
    return {"trust_env": False} if work_mode() else {}


def local_requests_options() -> dict[str, Any]:
    """The same for ``requests``, which has no per-call ``trust_env``."""
    if not work_mode():
        return {}
    # No redirects: ``requests`` reads the proxy variables again to follow one.
    return {
        "proxies": {"http": None, "https": None, "all": None},
        "allow_redirects": False,
    }


def local_urlopen(request: str | Request, timeout: float) -> Any:
    """The same for ``urllib``. Only http(s) URLs: ``file:`` is refused."""
    url = request.full_url if isinstance(request, Request) else request
    if urlsplit(url).scheme not in ("http", "https"):
        raise ValueError("local_urlopen only opens http(s) URLs")
    if not work_mode():
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected  # noqa: E501
        return urlopen(request, timeout=timeout)  # scheme checked above
    return build_opener(ProxyHandler({})).open(request, timeout=timeout)


def listed_claude_model(config: Any) -> str:
    """Work mode: the configured Claude model, which model lists must offer."""
    if config is None or not work_mode(config):
        return ""
    model = config.server.model or config.intelligence.default_model
    return model if model.startswith("claude-") else ""


def speech_allowed(backend: Any, local: str, config: Any = None) -> bool:
    """Whether work mode lets speech reach *backend*: only the *local* one."""
    return not work_mode(config) or getattr(backend, "backend_id", None) == local


def engine_allowed(key: str, engine: Any) -> bool:
    """Whether work mode lets content reach *engine*: Claude or this machine."""
    if key == "cloud":
        return True
    if key == "exo":  # loopback API, but inference is spread to peer machines
        return False
    if getattr(engine, "is_cloud", True):
        return False
    host = getattr(engine, "_host", None)
    return host is None or urlsplit(host).hostname in _LOOPBACK_HOSTS


def probe_keys(config: Any, keys: list[str]) -> list[str]:
    """Engine keys discovery may construct: no other cloud engine in work mode."""
    if not work_mode(config):
        return keys
    return [
        key
        for key in keys
        if key == "cloud" or not getattr(EngineRegistry.get(key), "is_cloud", False)
    ]


def pinned_engine(
    config: Any, engine_key: str | None, model: str | None
) -> tuple[str, Any]:
    """Return exactly the selected engine or raise; never a substitute."""
    from openjarvis.engine._discovery import _make_engine  # it imports this module

    key = engine_key or config.engine.default
    if key == "cloud":
        model = model or config.intelligence.default_model
        if model:  # a non-Claude model is not a key problem
            require_cloud_model(model)
        problem = (
            f"Work mode: Claude is unavailable (model '{model}'). Check "
            "ANTHROPIC_API_KEY in ~/.openjarvis/env and install the anthropic "
            "package (uv sync --extra inference-cloud). "
            "Nothing was sent to another provider."
        )
    else:
        problem = (
            f"Work mode: engine '{key}' is unavailable or not local. "
            "Nothing was sent to another provider."
        )
    try:
        if EngineRegistry.contains(key):
            engine = _make_engine(key, config)
            # Allowed first: a refused engine is not even contacted.
            if (
                engine_allowed(key, engine)
                and engine.health()
                and (model is None or engine.can_serve(model))
            ):
                return key, engine
    except WorkModeError:
        raise  # already says what is wrong
    except Exception as exc:
        raise WorkModeError(problem) from exc
    raise WorkModeError(problem)


# Free git reads: flags per subcommand, and settings that stop git starting a
# program named by the repository's own config.
_GIT_READ_FLAGS = {
    "status": ["--ignore-submodules=all"],
    "diff": ["--no-ext-diff", "--no-textconv", "--ignore-submodules=all"],
    "log": ["--no-ext-diff", "--no-textconv"],
}
_GIT_SAFE_CONFIG = [
    ("core.fsmonitor", "false"),
    ("core.hooksPath", "/dev/null"),
    ("diff.external", ""),
    ("log.showSignature", "false"),
    ("protocol.allow", "never"),
    # A repository's own per-protocol setting beats protocol.allow.
    *(
        (f"protocol.{name}.allow", "never")
        for name in ("ext", "file", "ssh", "git", "http", "https")
    ),
]
_REPO_SCOPES = {b"local", b"worktree"}  # global and system config are the user's
# Repo-named keys to override: filter drivers (blanked) and per-protocol allows.
_GIT_REPO_KEYS = r"^(filter\..*\.(clean|smudge|process)|protocol\..*\.allow)$"
_GIT_MIN_VERSION = (2, 31)  # GIT_CONFIG_COUNT
_GIT_UNREADABLE = (
    "Work mode: could not read the repository's git settings; git was not run."
)
_GIT_OUTSIDE = (
    "Work mode: git reads must stay inside the repository at repo_path and away "
    "from the OpenJarvis folder; git was not run."
)


@functools.lru_cache(maxsize=8)
def _git_version(git: str) -> tuple[int, ...]:
    out = subprocess.run([git, "--version"], capture_output=True, text=True)
    nums = re.findall(r"\d+", out.stdout)[:2]
    return tuple(int(n) for n in nums)


def _ident(path: Any) -> Optional[tuple[int, int]]:
    """The file's identity (device, inode), following links; None if absent."""
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    return st.st_dev, st.st_ino


def _inside(path: Any, ancestor: Any) -> bool:
    """Whether *path* is *ancestor* or below it, judged by file identity."""
    want = _ident(ancestor)
    if want is None:
        return False
    try:
        p = Path(path).resolve()
    except (OSError, RuntimeError):
        return False
    return any(_ident(a) == want for a in (p, *p.parents))


def rust_git(get_module: Callable[[], Any]) -> Any:
    """The Rust git tools; ``ImportError`` in work mode so the hardened CLI runs."""
    if work_mode():
        raise ImportError("work mode: git reads run through git_read_command")
    return get_module()


def git_read_command(
    args: list[str], cwd: str
) -> tuple[list[str], Optional[dict[str, str]]]:
    """Work mode: ``git status|diff|log`` that start no program the repo names.

    Returns the argv and environment to run. Other commands, and work mode
    off, come back unchanged with ``None`` (inherit the environment).
    """
    if len(args) < 2 or args[1] not in _GIT_READ_FLAGS or not work_mode():
        return args, None
    if _git_version(args[0]) < _GIT_MIN_VERSION:
        raise WorkModeError("Work mode: git reads need git 2.31 or later.")
    pairs = list(_GIT_SAFE_CONFIG)
    # The repository names its own filter drivers and protocols; override those.
    try:
        found = subprocess.run(
            [
                args[0],
                "config",
                "-z",
                "--show-scope",
                "--name-only",
                "--get-regexp",
                _GIT_REPO_KEYS,
            ],
            cwd=cwd,
            capture_output=True,
            timeout=30,
        )
    except OSError:
        found = None  # bad cwd: the real run fails the same way and says so
    except subprocess.TimeoutExpired as exc:
        raise WorkModeError(_GIT_UNREADABLE) from exc
    if found is not None:
        if found.returncode not in (0, 1):  # 1: no filter configured
            raise WorkModeError(_GIT_UNREADABLE)
        fields = found.stdout.split(b"\0")
        for scope, name in zip(fields[::2], fields[1::2]):
            if scope in _REPO_SCOPES:
                key = os.fsdecode(name)
                pairs.append((key, "never" if key.startswith("protocol.") else ""))
    # The environment form takes any key, even one with "=" in it.
    env = {k: v for k, v in os.environ.items() if k != "GIT_CONFIG_PARAMETERS"}
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for i, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    _stay_in_repo(args[0], cwd, env)
    argv = [args[0], "--no-pager", args[1], *_GIT_READ_FLAGS[args[1]], *args[2:]]
    return argv, env


def _stay_in_repo(git: str, cwd: str, env: dict[str, str]) -> None:
    """Refuse a repo whose work tree is elsewhere, or that covers our folder."""
    try:
        found = subprocess.run(
            [git, "rev-parse", "--show-toplevel", "--absolute-git-dir"],
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=30,
        )
    except OSError:
        return  # bad cwd: the real run fails the same way and says so
    except subprocess.TimeoutExpired as exc:
        raise WorkModeError(_GIT_UNREADABLE) from exc
    lines = found.stdout.split(b"\n")
    if found.returncode != 0 or len(lines) < 2:
        return  # not a work tree: git status/diff fail the same way
    top, git_dir = os.fsdecode(lines[0]), os.fsdecode(lines[1])
    home = get_config_dir()
    if (
        not _inside(cwd, top)
        or _inside(home, top)
        or _inside(top, home)
        or _inside(git_dir, home)
    ):
        raise WorkModeError(_GIT_OUTSIDE)


# Under the config dir: files that hold keys or tokens, names of work data,
# and folders of credentials.
_SECRET_FILES = ("env", "config.toml", "cloud-keys.env", ".vault_key")
_SECRET_NAMES = ("*.db", "*.db-wal", "*.db-shm", "*.sqlite*")
_SECRET_PATHS = ("connectors/*.json", "mcp/*.json", "whatsapp_baileys_bridge/auth*")
_PROCESS_DIRS = ("/proc", "/dev/fd")  # this process's memory, env, open files


def _norm(path: Path) -> str:
    """Absolute, parent links resolved, the name kept; lowercase (macOS disks)."""
    path = Path(os.path.abspath(path))
    try:
        path = path.parent.resolve() / path.name
    except (OSError, RuntimeError):
        pass
    return str(path).lower()


def _rel_by_identity(path: Path, root_id: tuple[int, int]) -> Optional[str]:
    """*path* relative to the config dir found by identity (aliases, firmlinks)."""
    path = Path(os.path.abspath(path))
    try:
        path = path.parent.resolve() / path.name
    except (OSError, RuntimeError):
        pass
    for parent in path.parents:
        if _ident(parent) == root_id:
            return path.relative_to(parent).as_posix().lower()
    return None


def _table(data: Any, key: str) -> dict:
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, dict) else {}


def _secret_files() -> list[Path]:
    """The config file, the vault key and an MCP servers file it names."""
    env = os.environ.get("OPENJARVIS_CONFIG")
    config = Path(env).expanduser() if env else get_config_path()
    files = [config]
    try:
        with open(config, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        return files
    except (OSError, ValueError) as exc:
        raise WorkModeError(f"Cannot read {config}: {exc}") from exc
    vault = _table(data, "security").get("vault_key_path")
    if isinstance(vault, str) and vault:
        files.append(Path(vault).expanduser())
    servers = _table(_table(data, "tools"), "mcp").get("servers")
    if isinstance(servers, str) and servers.strip()[:1] not in ("", "[", "{"):
        path = Path(servers.strip()).expanduser()
        files.append(path if path.is_absolute() else get_config_dir() / path)
    return files


# ClaudeSessionsConnector's default root; unreadable while that source is off.
CLAUDE_SESSIONS_ROOT = "~/.claude/projects"


def _sessions_off() -> bool:
    from openjarvis.work.sources import source_modes  # sources imports us

    return source_modes()["claude_sessions"] == "off"


def is_work_secret(path: Path) -> bool:
    """Work mode: *path*, any link on the way, or its target is a secret.

    Secrets: keys, tokens and databases under the config dir, the config file,
    the vault key, the MCP servers file, and this process's own files. The
    Claude sessions folder too, while that source is off.
    """
    if not work_mode():
        return False
    from openjarvis.security.file_policy import _paths_for_policy  # imports us

    home = get_config_dir()
    root, root_id = _norm(home) + os.sep, _ident(home)
    named = _secret_files() + [home / n for n in _SECRET_FILES]
    # By name (fail closed for files not there yet) and by file identity, which
    # also catches other names for the same file: links, aliases, hard links.
    exact = {_norm(p) for p in named}
    ids = {i for p in named if (i := _ident(p))}
    sessions = _norm(Path(CLAUDE_SESSIONS_ROOT).expanduser())
    for candidate in _paths_for_policy(Path(path)):
        p = _norm(candidate)
        if p in exact or any(p == d or p.startswith(d + "/") for d in _PROCESS_DIRS):
            return True
        if (p == sessions or p.startswith(sessions + "/")) and _sessions_off():
            return True
        if _ident(candidate) in ids:
            return True
        rels = [p[len(root) :]] if p.startswith(root) else []
        if root_id is not None:
            rels.append(_rel_by_identity(candidate, root_id))
        for rel in filter(None, rels):
            name = rel.rpartition("/")[2]
            if name in _SECRET_FILES or any(
                fnmatchcase(rel, pattern) for pattern in _SECRET_PATHS
            ):
                return True
            if any(fnmatchcase(name, pattern) for pattern in _SECRET_NAMES):
                return True
    return False


def auto_approve_allowed() -> bool:
    """Whether the proactive agent may approve its own actions (not in work mode)."""
    return not work_mode()


def refuse_all_pending(action_ids: Optional[list]) -> Optional[str]:
    """Work mode: ``execute_pending_actions`` must name the actions it runs."""
    if work_mode() and not action_ids:
        return "Work mode: name the action ids to run."
    return None


def reply_senders(config: Any = None) -> frozenset[str]:
    """``[work] reply_senders``: the ``"<channel>:<sender id>"`` pairs answered."""
    return frozenset(_work_section(config).get("reply_senders", []))


# Mail senders are only a From header, which anyone can write; replies go to an
# address the message chose. Work mode never auto-replies on these.
_UNAUTHENTICATED_SENDER = frozenset({"email", "gmail"})


def _sender_key(value: str) -> str:
    return str(value).strip().casefold()


def reply_allowed(
    channel: str, sender: str, config: Any = None, *, direct: bool = True
) -> bool:
    """Whether an inbound message may get any reply or agent run (off: always).

    Work mode: only a listed sender, in a direct (1:1) conversation, on a
    channel that authenticates its senders.
    """
    section = _work_section(config)
    if not section.get("enabled", False):
        return True
    listed = {_sender_key(x) for x in section.get("reply_senders", [])}
    if (
        direct
        and channel not in _UNAUTHENTICATED_SENDER
        and _sender_key(f"{channel}:{sender}") in listed
    ):
        return True
    digest = hashlib.sha256(_sender_key(sender).encode()).hexdigest()[:8]
    logger.warning(
        "Work mode: ignored a message on %s from sender %s (unlisted, not a "
        "direct chat, or a channel without authenticated senders)",
        channel,
        digest,
    )
    return False


def _direct_chat(cm: Any) -> bool:
    """Whether a channel message is from a 1:1 conversation, by what the channel
    provides. Unknown channels (Discord carries no DM marker) count as not."""
    channel, conv, sender = cm.channel, cm.conversation_id or "", cm.sender or ""
    if channel in ("twilio", "sendblue"):  # SMS / iMessage numbers: always 1:1
        return True
    if channel == "slack":  # D... = direct message; C/G = channels, groups
        return conv.startswith("D")
    if channel == "telegram":  # a private chat's id is the user's id
        return bool(conv) and conv == sender
    if channel == "whatsapp_baileys":  # groups end in @g.us
        return conv.endswith("@s.whatsapp.net")
    return False


def message_reply_allowed(cm: Any) -> bool:
    """``reply_allowed`` for a ``ChannelMessage`` (direct chats only)."""
    if not work_mode():
        return True
    return reply_allowed(cm.channel, cm.sender, direct=_direct_chat(cm))


def imessage_reply_allowed(chat_identifier: str, sender: str) -> bool:
    """iMessage daemon: only the chat's own contact (1:1), and only if listed."""
    direct = bool(sender) and _sender_key(sender) == _sender_key(chat_identifier)
    return reply_allowed("imessage", sender, direct=direct)


def bluebubbles_reply_allowed(data: Any) -> bool:
    """BlueBubbles webhook ``data``: a listed sender in a 1:1 chat only.

    A 1:1 chat's guid is ``<service>;-;<handle>``; groups use ``;+;``.
    """
    if not work_mode():
        return True
    data = data if isinstance(data, dict) else {}
    handle = data.get("handle") if isinstance(data.get("handle"), dict) else {}
    chats = data.get("chats")
    chat = chats[0] if isinstance(chats, list) and len(chats) == 1 else None
    guid = chat.get("guid") if isinstance(chat, dict) else None
    direct = isinstance(guid, str) and ";-;" in guid
    return reply_allowed("bluebubbles", handle.get("address", ""), direct=direct)


def agent_run_env(started: Optional[str] = None) -> Optional[dict[str, str]]:
    """Work mode: the environment for an approved agent run, without access keys.

    Drops ``OPENJARVIS_API_KEY`` and any variable holding the ``[server.auth]
    api_key`` that ``serve`` reads. ``started``: the approved run's item id,
    recorded as started now (the process is about to start). Work mode off:
    ``None`` (inherit).
    """
    if not work_mode():
        return None
    path = get_config_dir() / "config.toml"  # the file prepare_server reads
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as exc:
        raise WorkModeError(f"Cannot read {path}: {exc}") from exc
    key = _table(_table(data, "server"), "auth").get("api_key")
    env = {
        k: v
        for k, v in os.environ.items()
        if k != "OPENJARVIS_API_KEY" and not (key and v == key)
    }
    if started:
        from openjarvis.work.gate import agent_run_started  # gate imports us

        agent_run_started(started)
    return env
