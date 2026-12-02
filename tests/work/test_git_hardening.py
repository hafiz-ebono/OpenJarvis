"""Work mode: the free git read tools ignore repository settings that start programs."""

import re
import shutil
import subprocess

import pytest

from openjarvis.tools.git_tool import GitDiffTool, GitLogTool, GitStatusTool
from openjarvis.work.policy import WorkModeError


def _git_version():
    if shutil.which("git") is None:
        return ()
    out = subprocess.run(["git", "--version"], capture_output=True, text=True)
    return tuple(int(n) for n in re.findall(r"\d+", out.stdout)[:2])


# 2.31: config from the environment; 2.45: lazy fetch can be turned off.
pytestmark = pytest.mark.skipif(
    _git_version() < (2, 45), reason="needs git 2.45 or later"
)


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch):
    """CI runners have no git user; the test repos below need commits."""
    for kind in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{kind}_NAME", "t")
        monkeypatch.setenv(f"GIT_{kind}_EMAIL", "t@example.invalid")


@pytest.fixture
def repos(tmp_path_factory):
    """A folder outside the OpenJarvis folder (tmp_path is that folder here)."""
    return tmp_path_factory.mktemp("repos")


SIGNATURE = (
    "echo '[GNUPG:] SIG_CREATED ' >&2\n"
    "printf -- '-----BEGIN PGP SIGNATURE-----\\nx\\n-----END PGP SIGNATURE-----\\n'"
)


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _script(path, body):
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


def _hostile(tmp_path):
    """Repositories whose own config starts a program; each leaves a mark."""
    marks, bin_dir, hooks = tmp_path / "marks", tmp_path / "bin", tmp_path / "hooks"
    for d in (marks, bin_dir, hooks):
        d.mkdir()

    def prog(name, extra=""):
        return _script(bin_dir / name, f'touch "{marks}/{name}"\n{extra}')

    gpg = prog("gpg", SIGNATURE)
    _script(hooks / "post-index-change", f'touch "{marks}/hook"')

    def repo(name, config):
        path = tmp_path / name
        _git(tmp_path, "init", "-q", str(path))
        (path / "f.txt").write_text("a\n")
        (path / ".gitattributes").write_text("*.txt filter=x=y diff=t\n")
        _git(path, "add", ".")
        _git(path, "-c", f"gpg.program={gpg}", "commit", "-qS", "-m", "i")
        for key, value in config.items():
            _git(path, "config", key, value)
        (path / "f.txt").write_text("a\nb\n")
        return path

    main = repo(
        "main",
        {
            "core.fsmonitor": prog("fsmonitor"),
            "diff.external": prog("ext"),
            "filter.x=y.clean": prog("clean", "cat"),
            "log.showSignature": "true",
            "gpg.program": gpg,
            "core.hooksPath": str(hooks),
        },
    )
    textconv = repo("textconv", {"diff.t.textconv": prog("textconv", 'cat "$1"')})

    # A partial clone whose promisor remote starts a program to fetch a blob.
    src = repo("src", {"uploadpack.allowFilter": "true"})
    lazy = tmp_path / "lazy"
    _git(
        tmp_path,
        "clone",
        "-q",
        "--no-checkout",
        "--filter=blob:none",
        f"file://{src}",
        str(lazy),
    )
    _git(lazy, "config", "remote.origin.url", f"ext::sh -c touch% {marks}/lazy")
    _git(lazy, "config", "protocol.ext.allow", "always")
    for mark in marks.iterdir():  # signing the commits above left one
        mark.unlink()
    return main, textconv, lazy, marks


def _read_everything(main, textconv, lazy):
    results = [GitStatusTool().execute(repo_path=str(main))]
    for repo in (main, textconv):
        results += [
            GitDiffTool().execute(repo_path=str(repo)),
            GitDiffTool().execute(repo_path=str(repo), staged=True),
            GitDiffTool().execute(repo_path=str(repo), path="f.txt"),
        ]
    results.append(GitLogTool().execute(repo_path=str(main), count=1))
    results.append(GitDiffTool().execute(repo_path=str(lazy), staged=True))
    return results


ALL_MARKS = {"fsmonitor", "hook", "ext", "clean", "gpg", "textconv", "lazy"}


def test_work_off_runs_repo_programs_as_upstream(work_off, repos):
    # The control: without work mode every planted program runs, so the
    # work-mode test below would notice a missing guard.
    main, textconv, lazy, marks = _hostile(repos)
    _read_everything(main, textconv, lazy)
    assert {p.name for p in marks.iterdir()} == ALL_MARKS


def test_work_mode_git_reads_start_no_repo_program(work_on, repos):
    main, textconv, lazy, marks = _hostile(repos)
    results = _read_everything(main, textconv, lazy)
    assert [p.name for p in marks.iterdir()] == []
    status = results[0]
    assert status.success and "f.txt" in status.content
    assert results[1].success and "+b" in results[1].content
    assert results[-2].success and results[-2].content.strip()  # git log


def test_work_mode_leaves_other_git_commands_alone(work_on, monkeypatch):
    from openjarvis.tools import git_tool

    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"], seen["env"] = argv, kwargs.get("env")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(git_tool.subprocess, "run", fake_run)
    git_tool._run_git(["git", "commit", "-m", "x"], cwd=".")
    assert seen == {"argv": ["git", "commit", "-m", "x"], "env": None}


def test_unreadable_setting_is_not_turned_into_a_tool_error(work_on, tmp_path):
    work_on.write_text("[work\n")
    for tool in (GitStatusTool(), GitDiffTool(), GitLogTool()):
        with pytest.raises(WorkModeError):
            tool.execute(repo_path=str(tmp_path))


def _plain_repo(path):
    _git(path.parent, "init", "-q", str(path))
    (path / "f.txt").write_text("a\n")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "i")
    (path / "f.txt").write_text("a\nb\n")
    return path


def _all_reads(path):
    return [
        GitStatusTool().execute(repo_path=str(path)),
        GitDiffTool().execute(repo_path=str(path)),
        GitLogTool().execute(repo_path=str(path), count=1),
    ]


def test_work_tree_elsewhere_is_refused(work_on, repos):
    other = repos / "other"
    other.mkdir()
    (other / "notes.txt").write_text("not in the repo\n")
    repo = _plain_repo(repos / "repo")
    _git(repo, "config", "core.worktree", str(other))
    for tool in (GitStatusTool(), GitDiffTool()):
        with pytest.raises(WorkModeError, match="stay inside the repository"):
            tool.execute(repo_path=str(repo))


def test_repo_covering_the_openjarvis_folder_is_refused(work_on, tmp_path):
    # tmp_path is the OpenJarvis folder; a repo around it could show its files.
    _plain_repo(tmp_path)
    with pytest.raises(WorkModeError, match="away from the OpenJarvis folder"):
        GitStatusTool().execute(repo_path=str(tmp_path))


def test_normal_repo_subfolder_and_submodule_work(work_on, repos):
    repo = _plain_repo(repos / "repo")
    (repo / "sub").mkdir()
    assert all(r.success for r in _all_reads(repo / "sub"))
    inner = _plain_repo(repos / "inner")
    _git(inner, "commit", "-qam", "two")
    _git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(inner),
        "mod",
    )
    results = _all_reads(repo / "mod")
    assert all(r.success for r in results), results
    assert "f.txt" not in results[0].content  # the submodule is clean


def test_status_does_not_enter_submodules(work_on, work_off_marks):
    repo, marks = work_off_marks
    for result in _all_reads(repo):
        assert result.success, result
    assert [p.name for p in marks.iterdir()] == []


@pytest.fixture
def work_off_marks(repos):
    """A repo whose submodule names its own filter program (planted after add)."""
    marks = repos / "marks"
    marks.mkdir()
    prog = _script(repos / "clean", f'touch "{marks}/clean"\ncat')
    inner = _plain_repo(repos / "inner")
    (inner / ".gitattributes").write_text("*.txt filter=sub\n")
    _git(inner, "add", ".")
    _git(inner, "commit", "-qm", "attrs")
    repo = _plain_repo(repos / "repo")
    _git(
        repo,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(inner),
        "mod",
    )
    mod = repo / "mod"
    _git(mod, "config", "filter.sub.clean", prog)
    text = (mod / "f.txt").read_text()
    (mod / "f.txt").write_text(text.replace("a", "z"))  # same size: git reads it
    return repo, marks


def test_submodule_program_runs_without_work_mode(work_off, work_off_marks):
    repo, marks = work_off_marks
    subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True)
    assert [p.name for p in marks.iterdir()] == ["clean"]


def test_git_log_does_not_swallow_work_mode_error(work_on, monkeypatch):
    from openjarvis.core.types import ToolResult
    from openjarvis.tools import git_tool

    def refuse(_get):
        raise WorkModeError("unreadable")

    monkeypatch.setattr(git_tool, "rust_git", refuse)
    monkeypatch.setattr(
        git_tool, "_run_git", lambda cmd, cwd: ToolResult("git_log", "ran", True)
    )
    with pytest.raises(WorkModeError):
        GitLogTool().execute(repo_path=".", count=1)
