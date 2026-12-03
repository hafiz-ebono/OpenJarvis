"""Leak guard: this fork is public, so nothing secret or personal may be added.

Scans everything this branch adds relative to a base ref, across every commit
(a secret committed then deleted is still in pushed history). The base is
``$LEAK_GUARD_BASE`` if set, else whichever merge-base with ``upstream/main``
or ``origin/main`` is fewest commits behind ``HEAD``. If the base cannot be
resolved (or git is missing) the scan is skipped locally and FAILS when ``$CI``
is set, so it cannot be silently dead in CI. The one CI exception is a shallow
checkout, which has no history to compare against: that case is skipped.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FORBIDDEN_DIRS = ("docs/superpowers/", ".claude/", ".planning/", ".superpowers/")

SECRET_PATTERNS = {
    "anthropic key": re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
    "aws key id": re.compile(r"AKIA[0-9A-Z]{16}"),
    "github token": re.compile(r"gh[pousr]_[A-Za-z0-9]{36}"),
    "slack token": re.compile(r"xox[abpr]-[0-9A-Za-z-]{20,}"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "bearer token": re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{30,}"),
    "trello token": re.compile(r"ATTA[0-9a-fA-F]{64}"),
    # A bare 32-hex string is too common (hashes); only flag it as a key.
    "trello api key": re.compile(
        r"(?:TRELLO_API_KEY\s*[=:]\s*[\"']?|key=)(?<![0-9a-fA-F])"
        r"[0-9a-fA-F]{32}(?![0-9a-fA-F])"
    ),
}
# Deliberate test fixtures, allowed only in these exact shapes.
FAKE_ANTHROPIC = re.compile(r"sk-ant-FAKE[A-Za-z0-9_-]*")
# Made-up AWS-shaped id used by redaction tests in test_claude_sessions.py.
ALLOWED_FAKES = ("AKIAABCDEFGHIJKLMNOP",)
HOME_PATH = re.compile(r"(?:/Users/|/home/|[A-Za-z]:\\Users\\)([A-Za-z0-9._-]+)[/\\]")
# Placeholder usernames allowed in docs/tests; anything else is a real path.
PLACEHOLDER_USERS = {"you", "name", "user", "username", "USER"}


class BaseUnavailable(Exception):
    pass


def _git(repo: Path, *args: str) -> str:
    try:
        return subprocess.run(
            ["git", "-c", "core.quotepath=off", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).stdout
    except FileNotFoundError as exc:  # git binary missing
        raise BaseUnavailable("git executable not found") from exc


def scan_added_line(line: str) -> list[str]:
    hits = []
    for label, rx in SECRET_PATTERNS.items():
        for m in rx.finditer(line):
            tok = m.group(0)
            if label == "anthropic key" and FAKE_ANTHROPIC.fullmatch(tok):
                continue
            if tok in ALLOWED_FAKES:
                continue
            hits.append(label)
    for m in HOME_PATH.finditer(line):
        user = m.group(1)
        if user not in PLACEHOLDER_USERS and not user.startswith("<"):
            hits.append("personal home path")
    return hits


def changed_paths(repo: Path, base: str) -> list[str]:
    """Destination paths added/changed in ANY commit of base..HEAD (a file
    added under a forbidden dir and later deleted is still in history)."""
    out = _git(
        repo, "log", "--name-only", "-z", "--format=", "--diff-filter=ACMRT",
        f"{base}..HEAD",
    )  # fmt: skip
    paths = (p.strip("\n") for p in out.split("\0"))
    return list(dict.fromkeys(p for p in paths if p))


def added_lines(repo: Path, base: str):
    """Yield (path, line) for every added line of every commit in base..HEAD."""
    out = _git(
        repo, "log", "-p", "-U0", "--no-color", "--no-ext-diff", "--format=",
        f"{base}..HEAD",
    )  # fmt: skip
    current, prev = "", ""
    for line in out.splitlines():
        if line.startswith("+++ ") and prev.startswith("--- "):
            current = line[4:].removeprefix("b/")
        elif line.startswith("+") and not line.startswith("+++ "):
            yield current, line[1:]
        elif line.startswith("+++ "):  # content line that starts with "++"
            yield current, line[1:]
        prev = line


def scan_repo(repo: Path, base: str) -> list[str]:
    hits = [
        f"{p}: forbidden path"
        for p in changed_paths(repo, base)
        if p.startswith(FORBIDDEN_DIRS)
    ]
    for path, line in added_lines(repo, base):
        hits += [f"{path}: {label}" for label in scan_added_line(line)]
    return hits


def resolve_base(repo: Path) -> str:
    ref = os.environ.get("LEAK_GUARD_BASE")
    try:
        if ref:
            return _git(repo, "rev-parse", "--verify", ref).strip()
    except subprocess.CalledProcessError as exc:
        raise BaseUnavailable(f"cannot resolve LEAK_GUARD_BASE={ref}") from exc
    bases = []
    for remote in ("upstream", "origin"):
        ref = f"refs/remotes/{remote}/main"  # full: a local branch must not match
        try:
            bases.append(_git(repo, "merge-base", "HEAD", ref).strip())
        except subprocess.CalledProcessError:
            continue
    if not bases:
        raise BaseUnavailable(
            "cannot resolve base (fetch upstream/main or origin/main, "
            "or set LEAK_GUARD_BASE)"
        )
    # Newest base = fewest commits to HEAD, so a stale fork does not make the
    # scan cover already-public upstream commits.
    return min(
        bases, key=lambda b: int(_git(repo, "rev-list", "--count", f"{b}..HEAD"))
    )


# ---- self-tests -----------------------------------------------------------


def _fake_secrets() -> dict[str, str]:
    """Secret-shaped strings built from pieces so this file holds none."""
    return {
        "anthropic key": "sk-ant-" + "api03-" + "A" * 24,
        "aws key id": "AKI" + "A" + "B" * 16,
        "github token": "gh" + "p_" + "a" * 36,
        "slack token": "xo" + "xb-" + "1" * 20,
        "private key": "-----BEGIN " + "RSA PRIVATE" + " KEY-----",
        "bearer token": "Bearer " + "z" * 32,
        "trello token": "AT" + "TA" + "0f" * 32,
        "trello api key": "TRELLO_API_KEY=" + "ab" * 16,
    }


def test_scanner_flags_every_secret_shape():
    for label, secret in _fake_secrets().items():
        assert scan_added_line(f"x={secret}") == [label], label


def test_scanner_fake_fixture_exemption_is_narrow():
    fake = "sk-ant-FAKE123456789012345"
    real = _fake_secrets()["anthropic key"]
    assert scan_added_line(fake) == []
    assert scan_added_line(f"{fake} then {real}") == ["anthropic key"]
    assert scan_added_line("sk-ant-" + "x" * 20 + "FAKE") == ["anthropic key"]


def test_scanner_flags_personal_paths_not_placeholders():
    for p in ("/Users/" + "alice/x", "/home/" + "bob/x", "C:\\Users\\" + "carol\\x"):
        assert scan_added_line(p) == ["personal home path"], p
    for p in ("/Users/you/x", "/Users/<name>/x", "/home/user/x", "C:\\Users\\USER\\x"):
        assert scan_added_line(p) == [], p


def _repo(tmp_path: Path) -> Path:
    def g(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)

    g("init", "-q")
    g("config", "user.email", "t@example.invalid")
    g("config", "user.name", "t")
    g("config", "commit.gpgsign", "false")
    (tmp_path / "keep.txt").write_text("hello\n")
    g("add", ".")
    g("commit", "-qm", "base")
    return tmp_path


def _commit(repo: Path, msg: str, *add_args: str):
    subprocess.run(["git", "add", "-A", *add_args], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", msg], cwd=repo, check=True)


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").strip()


def test_scan_catches_secret_added_then_deleted(tmp_path):
    repo = _repo(tmp_path)
    base = _head(repo)
    (repo / "notes.txt").write_text(_fake_secrets()["github token"] + "\n")
    _commit(repo, "add")
    (repo / "notes.txt").unlink()
    _commit(repo, "remove")
    assert scan_repo(repo, base) == ["notes.txt: github token"]  # history is scanned


def test_trello_key_needs_key_context_and_exact_length():
    hexkey = "ab" * 16
    assert scan_added_line(f"key={hexkey}&token=x") == ["trello api key"]
    assert scan_added_line(f'TRELLO_API_KEY: "{hexkey}"') == ["trello api key"]
    assert scan_added_line(f"sha {hexkey}") == []  # bare hash: not flagged
    assert scan_added_line(f"key={hexkey}ff") == []  # longer hex: not a key
    assert scan_added_line("AT" + "TA" + "0f" * 31) == []  # too short


def test_scan_flags_forbidden_dir_added_then_deleted(tmp_path):
    repo = _repo(tmp_path)
    base = _head(repo)
    (repo / ".claude").mkdir()
    (repo / ".claude" / "memory.md").write_text("notes\n")
    _commit(repo, "add")
    (repo / ".claude" / "memory.md").unlink()
    _commit(repo, "remove")
    assert _git(repo, "diff", "--name-only", base, "HEAD") == ""  # net diff clean
    assert scan_repo(repo, base) == [".claude/memory.md: forbidden path"]


def test_base_ignores_a_stale_origin_when_upstream_is_newer(tmp_path, monkeypatch):
    monkeypatch.delenv("LEAK_GUARD_BASE", raising=False)
    repo = _repo(tmp_path)
    stale = _head(repo)
    (repo / "a.txt").write_text("a\n")
    _commit(repo, "upstream work")
    newer = _head(repo)
    (repo / "b.txt").write_text("b\n")
    _commit(repo, "ours")
    _git(repo, "update-ref", "refs/remotes/origin/main", stale)
    _git(repo, "update-ref", "refs/remotes/upstream/main", newer)
    assert resolve_base(repo) == newer


@pytest.mark.parametrize(
    "newer_remote, stale_remote", [("upstream", "origin"), ("origin", "upstream")]
)
def test_base_is_the_newer_remote_never_a_local_branch(
    tmp_path, monkeypatch, newer_remote, stale_remote
):
    monkeypatch.delenv("LEAK_GUARD_BASE", raising=False)
    repo = _repo(tmp_path)
    stale = _head(repo)
    (repo / "a.txt").write_text("a\n")
    _commit(repo, "upstream work")
    newer = _head(repo)
    (repo / "b.txt").write_text("b\n")
    _commit(repo, "ours")
    _git(repo, "update-ref", f"refs/remotes/{stale_remote}/main", stale)
    _git(repo, "update-ref", f"refs/remotes/{newer_remote}/main", newer)
    # Local branches with the same short names must not hide commits from the scan.
    _git(repo, "branch", "upstream/main", "HEAD")
    _git(repo, "branch", "origin/main", "HEAD")
    assert resolve_base(repo) == newer


def test_git_output_that_is_not_utf8_does_not_crash(tmp_path):
    repo = _repo(tmp_path)
    base = _head(repo)
    (repo / "latin1.txt").write_bytes(b"caf\xe9\n")
    _commit(repo, "latin1")
    assert scan_repo(repo, base) == []


def test_scan_clean_repo_has_no_hits(tmp_path):
    repo = _repo(tmp_path)
    base = _head(repo)
    (repo / "ok.txt").write_text("nothing secret\n")
    _commit(repo, "ok")
    assert scan_repo(repo, base) == []


def test_scan_flags_rename_into_forbidden_dir_and_unusual_names(tmp_path):
    repo = _repo(tmp_path)
    base = _head(repo)
    (repo / ".claude").mkdir()
    subprocess.run(["git", "mv", "keep.txt", ".claude/keep.txt"], cwd=repo, check=True)
    (repo / ".planning").mkdir()
    (repo / ".planning" / "ünï file.md").write_text("x\n")
    (repo / "sp ace.txt").write_text("x\n")
    _commit(repo, "move")
    hits = scan_repo(repo, base)
    assert ".claude/keep.txt: forbidden path" in hits
    assert ".planning/ünï file.md: forbidden path" in hits
    assert not any(h.startswith("sp ace.txt") for h in hits)


# ---- the real guard -------------------------------------------------------


def unavailable_outcome(repo: Path, exc: BaseUnavailable) -> tuple[str, str]:
    """("fail" | "skip", message) for a base that cannot be resolved."""
    if not os.environ.get("CI"):
        return "skip", str(exc)
    try:
        shallow = _git(repo, "rev-parse", "--is-shallow-repository").strip() == "true"
    except (BaseUnavailable, subprocess.CalledProcessError):
        shallow = False
    if shallow:
        return "skip", f"shallow CI checkout has no base history to scan: {exc}"
    return "fail", f"leak guard cannot run in CI: {exc}"


def test_tracked_files_have_no_secrets():
    try:
        base = resolve_base(ROOT)
    except BaseUnavailable as exc:
        outcome, message = unavailable_outcome(ROOT, exc)
        (pytest.fail if outcome == "fail" else pytest.skip)(message)
    hits = scan_repo(ROOT, base)
    assert not hits, "possible leaks:\n" + "\n".join(hits)


def _no_base_outcome(repo: Path, monkeypatch, ci: str | None) -> str:
    monkeypatch.delenv("LEAK_GUARD_BASE", raising=False)
    monkeypatch.delenv("CI", raising=False)
    if ci:
        monkeypatch.setenv("CI", ci)
    with pytest.raises(BaseUnavailable) as exc:
        resolve_base(repo)
    return unavailable_outcome(repo, exc.value)[0]


def _shallow_clone(repo: Path, dest: Path) -> Path:
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", repo.as_uri(), str(dest)],
        check=True,
        capture_output=True,
    )
    # a clone's origin/main would resolve; CI's checkout has none
    _git(dest, "update-ref", "-d", "refs/remotes/origin/main")
    return dest


def test_no_base_in_shallow_ci_checkout_is_skipped(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    src = _repo(tmp_path / "src")
    (src / "more.txt").write_text("more\n")
    _commit(src, "second")
    shallow = _shallow_clone(src, tmp_path / "shallow")
    assert _git(shallow, "rev-parse", "--is-shallow-repository").strip() == "true"
    assert _no_base_outcome(shallow, monkeypatch, "true") == "skip"


def test_no_base_in_full_ci_checkout_fails(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    assert _git(repo, "rev-parse", "--is-shallow-repository").strip() == "false"
    assert _no_base_outcome(repo, monkeypatch, "true") == "fail"


def test_no_base_outside_ci_is_skipped(tmp_path, monkeypatch):
    assert _no_base_outcome(_repo(tmp_path), monkeypatch, None) == "skip"


def test_gitignore_covers_ai_tooling_dirs():
    lines = {
        ln.strip().rstrip("/") for ln in (ROOT / ".gitignore").read_text().splitlines()
    }
    for d in (".planning", ".superpowers", "docs/superpowers", ".claude"):
        assert d in lines, f"{d}/ missing from .gitignore"
