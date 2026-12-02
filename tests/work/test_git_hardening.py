"""Work mode: the free git read tools ignore repository settings that start programs."""

import subprocess

from openjarvis.tools.git_tool import GitDiffTool, GitLogTool, GitStatusTool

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


def test_work_off_runs_repo_programs_as_upstream(work_off, tmp_path):
    # The control: without work mode every planted program runs, so the
    # work-mode test below would notice a missing guard.
    main, textconv, lazy, marks = _hostile(tmp_path)
    _read_everything(main, textconv, lazy)
    assert {p.name for p in marks.iterdir()} == ALL_MARKS


def test_work_mode_git_reads_start_no_repo_program(work_on, tmp_path):
    main, textconv, lazy, marks = _hostile(tmp_path)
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
    import pytest

    from openjarvis.work.policy import WorkModeError

    work_on.write_text("[work\n")
    for tool in (GitStatusTool(), GitDiffTool(), GitLogTool()):
        with pytest.raises(WorkModeError):
            tool.execute(repo_path=str(tmp_path))
