"""``jarvis work start``: run the server and hand the browser the access key once.

The browser gets ``http://127.0.0.1:<port>/#ojw=<token>``. A fragment is never
sent to a server, so the token is in no server or proxy log. The child server
gets only ``sha256(token)``; the page trades the token once, within
``BOOTSTRAP_TTL`` seconds, at ``EXCHANGE_PATH`` for the access key. The access
key itself is never in a URL, argv or output.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from typing import Any

import click

from openjarvis.work.policy import local_urlopen, work_mode

BOOTSTRAP_ENV = "OPENJARVIS_WORK_BOOTSTRAP"
BOOTSTRAP_TTL = 300.0
EXCHANGE_PATH = "/work-auth/exchange"
_MAX_BODY = 1024
_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,128}")
_DENIED = {"error": "invalid or used"}
_NO_STORE = {"Cache-Control": "no-store"}
_clock = time.monotonic


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def mount_bootstrap(app: Any, api_key: str) -> None:
    """Add the one-shot exchange route; a no-op unless ``start`` asked for it."""
    expected = os.environ.pop(BOOTSTRAP_ENV, "")  # never passed on further
    if not expected or not api_key or not work_mode():
        return
    from fastapi.responses import JSONResponse

    deadline = _clock() + BOOTSTRAP_TTL
    lock = threading.Lock()
    used = False

    def deny(status: int = 403) -> JSONResponse:
        return JSONResponse(_DENIED, status_code=status, headers=_NO_STORE)

    async def work_auth_exchange(request: Any) -> JSONResponse:
        nonlocal used
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > _MAX_BODY:
                return deny(413)
        origin = request.headers.get("origin")  # browsers send it on every POST
        port = (request.scope.get("server") or ("", 0))[1]  # the socket, not Host
        if origin not in (
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
        ):
            return deny()
        try:
            token = json.loads(body).get("token")
        except (ValueError, AttributeError):
            return deny()
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            return deny()
        with lock:
            if used or _clock() > deadline:
                return deny()
            if not hmac.compare_digest(_digest(token), expected):
                return deny()
            used = True
        return JSONResponse({"api_key": api_key}, headers=_NO_STORE)

    # A plain route: the handler takes the raw request, no body model.
    app.router.add_route(
        EXCHANGE_PATH, work_auth_exchange, methods=["POST"], include_in_schema=False
    )


def _stop(child: Any) -> None:
    child.terminate()
    try:
        child.wait(10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def run_start(
    *,
    port: int | None,
    open_browser: bool = True,
    popen=subprocess.Popen,
    opener=webbrowser.open,
    probe=local_urlopen,
    sleep=time.sleep,
) -> int:
    from openjarvis.core.config import load_config
    from openjarvis.recipes.work_status import load_work_env
    from openjarvis.work import doctor, sources
    from openjarvis.work.policy import prepare_server

    load_work_env()
    was_loose = doctor.folder_loose()  # load_config tightens the folder
    config = load_config()
    if not work_mode(config):
        click.echo("Work mode is off; run uv run jarvis work setup")
        return 1
    # Before prepare_server and doctor, which refuse a drifted tool config.
    for line in sources.reconcile_config():
        click.echo(line)
    prepare_server(config)  # WorkModeError (no access key) stops here
    # Before doctor, which fails while an off source is still indexed.
    try:
        sources.purge_off_sources()
    except sqlite3.Error:  # fail closed: no server over a half-cleaned index
        click.echo(
            "Not safe to start: the knowledge index is in use or unreadable; "
            "stop any running server and run uv run jarvis work start again"
        )
        return 1
    failed = [
        c.name
        for c in doctor.run_checks(config, folder_was_loose=was_loose)
        if c.status == "FAIL"
    ]
    if failed:
        click.echo(
            f"Not safe to start: {', '.join(failed)}; run uv run jarvis work doctor"
        )
        return 1

    host = "127.0.0.1"
    port = port or config.server.port
    try:
        with socket.socket() as s:
            s.bind((host, port))
    except OSError:
        click.echo(
            f"Port {port} is in use. Stop the other server or run: "
            f"uv run jarvis work start --port {port + 1}"
        )
        return 1

    token = secrets.token_urlsafe(32)
    argv = [sys.executable, "-m", "openjarvis.cli", "serve"]
    child = popen(
        [*argv, "--host", host, "--port", str(port)],
        env={**os.environ, BOOTSTRAP_ENV: _digest(token)},
    )
    base = f"http://{host}:{port}/"
    try:
        for _ in range(120):  # 0.5 s apart: 60 s
            if child.poll() is not None:
                click.echo("Error: the server stopped; see the output above.")
                return child.returncode or 1
            try:
                probe(f"{base}health", timeout=2).close()
                break
            except OSError:
                sleep(0.5)
        else:
            _stop(child)
            click.echo("Error: the server did not answer within 60 seconds.")
            return 1
        if child.poll() is not None:  # something else answered /health
            click.echo("Error: the server stopped; see the output above.")
            return child.returncode or 1

        one_time = f"{base}#ojw={token}"
        if open_browser and opener(one_time):
            click.echo(f"Open: {base}")
        else:
            click.echo(f"Open this link within 5 minutes (works once): {one_time}")
        click.echo("Press Ctrl-C to stop.")
        return child.wait()
    except KeyboardInterrupt:
        _stop(child)
        click.echo("Stopped.")
        return 0
    except BaseException:  # never leave the server running on our way out
        _stop(child)
        raise


__all__ = [
    "BOOTSTRAP_ENV",
    "BOOTSTRAP_TTL",
    "EXCHANGE_PATH",
    "mount_bootstrap",
    "run_start",
]
