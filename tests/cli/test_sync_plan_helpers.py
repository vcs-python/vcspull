"""Tests for sync planner helper utilities."""

from __future__ import annotations

import collections.abc as cabc
import contextlib
import dataclasses
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import threading
import time
import typing as t

import pytest
from libvcs.pytest_plugin import (
    hg_remote_repo_single_commit_post_init,
    skip_if_hg_missing,
    skip_if_svn_missing,
)

from tests.helpers import write_config
from vcspull._internal.sync import login_hint
from vcspull._internal.worktree_sync import (
    WorktreeAction,
    WorktreePlanEntry,
    WorktreeSyncResult,
)
from vcspull.cli import cli
from vcspull.cli._output import PlanAction
from vcspull.cli.status import _stop_checks
from vcspull.cli.sync import (
    SyncPlanConfig,
    _ask_server,
    _build_plan_entry,
    _failure_hint,
    _maybe_fetch,
    sync,
)

if t.TYPE_CHECKING:
    from libvcs.pytest_plugin import CreateRepoFn
    from libvcs.sync.git import GitSync

    from vcspull.types import ConfigDict


CompletedProcessArgs: t.TypeAlias = (
    str
    | bytes
    | os.PathLike[str]
    | os.PathLike[bytes]
    | cabc.Sequence[str | bytes | os.PathLike[str] | os.PathLike[bytes]]
)


class MaybeFetchFixture(t.NamedTuple):
    """Fixture for a fetch that ``sync --dry-run`` makes, with a stand-in for git."""

    test_id: str
    config: SyncPlanConfig
    git: str | None
    expected: tuple[bool, str | None]


_FETCH = SyncPlanConfig(fetch=True, offline=False, timeout=5)

MAYBE_FETCH_FIXTURES: list[MaybeFetchFixture] = [
    MaybeFetchFixture(
        test_id="ok",
        config=_FETCH,
        git="exit 0",
        expected=(True, None),
    ),
    MaybeFetchFixture(
        test_id="missing-git-executable",
        config=_FETCH,
        git=None,
        expected=(False, "git executable not found"),
    ),
    MaybeFetchFixture(
        test_id="fails",
        config=_FETCH,
        git="echo rejected >&2; exit 1",
        expected=(False, "rejected"),
    ),
    MaybeFetchFixture(
        test_id="fails-without-a-word",
        config=_FETCH,
        git="exit 3",
        expected=(False, "git fetch failed with exit code 3"),
    ),
    MaybeFetchFixture(
        test_id="never-prompts",
        config=_FETCH,
        git='echo "$GIT_TERMINAL_PROMPT" >&2; exit 1',
        expected=(False, "0"),
    ),
    MaybeFetchFixture(
        test_id="hangs",
        config=dataclasses.replace(_FETCH, timeout=1),
        git="sleep 987 & sleep 987",
        expected=(False, "git fetch timed out after 1s"),
    ),
    MaybeFetchFixture(
        test_id="fetch-disabled",
        config=SyncPlanConfig(fetch=False, offline=False),
        git="exit 1",
        expected=(True, None),
    ),
    MaybeFetchFixture(
        test_id="offline",
        config=SyncPlanConfig(fetch=True, offline=True),
        git="exit 1",
        expected=(True, None),
    ),
]


@pytest.mark.parametrize(
    list(MaybeFetchFixture._fields),
    MAYBE_FETCH_FIXTURES,
    ids=[fixture.test_id for fixture in MAYBE_FETCH_FIXTURES],
)
def test_maybe_fetch_behaviour(
    test_id: str,
    config: SyncPlanConfig,
    git: str | None,
    expected: tuple[bool, str | None],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fetch reports why it failed, and a hung one leaves nothing running."""
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    tools = tmp_path / "bin"
    tools.mkdir()
    for tool in ("ps", "sleep"):
        found = shutil.which(tool)
        assert found is not None
        (tools / tool).symlink_to(found)
    if git is not None:
        (tools / "git").write_text(f"#!/bin/sh\n{git}\n", encoding="utf-8")
        (tools / "git").chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))

    assert _maybe_fetch(tmp_path / "repo", config=config) == expected

    processes = subprocess.run(
        ["ps", "-A", "-o", "args="], capture_output=True, text=True, check=True
    ).stdout
    assert "sleep 987" not in processes


def test_maybe_fetch_without_a_checkout(tmp_path: pathlib.Path) -> None:
    """There is nothing to fetch into yet."""
    assert _maybe_fetch(tmp_path, config=_FETCH) == (True, None)


def _build_state(checkout: pathlib.Path, other: pathlib.Path, state: str) -> None:
    """Bring a checkout of ``main`` into one state."""

    def commit(path: pathlib.Path, name: str) -> None:
        (path / name).write_text(name, encoding="utf-8")
        _git(path, "add", name)
        _git(path, "commit", "--quiet", "--message", name)

    if "behind" in state:
        commit(other, "theirs")
        _git(other, "push", "--quiet", "origin", "main")
    if state == "commits on no branch":
        _git(checkout, "checkout", "--quiet", "--detach")
    if state == "on another branch":
        _git(checkout, "checkout", "--quiet", "-b", "topic")
    if "ahead" in state or state == "commits on no branch":
        commit(checkout, "mine")
    if "dirty" in state:
        (checkout / "file").write_text("changed", encoding="utf-8")
    if "worktree inside" in state:
        if "ignored" in state:
            with (checkout / ".git" / "info" / "exclude").open("a") as file:
                file.write("trees/\n")
        _git(checkout, "worktree", "add", "--quiet", "--detach", "trees/fix")
    if state == "unfinished cherry-pick":
        _git(checkout, "checkout", "--quiet", "-b", "topic", "v1")
        commit(checkout, "mine")
        _git(checkout, "checkout", "--quiet", "main")
        _git(checkout, "cherry-pick", "--no-commit", "topic")
        _git(checkout, "update-ref", "CHERRY_PICK_HEAD", "topic")
    if "folder" in state or state == "missing":
        shutil.rmtree(checkout)
    if "folder" in state:
        checkout.mkdir()
    if state == "folder with files":
        (checkout / "file").write_text("mine", encoding="utf-8")


def _git(path: pathlib.Path, *args: str) -> str:
    """Run git as a user of its own, and return the output."""
    identity = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
    return subprocess.run(
        ["git", "-C", str(path), *identity, *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _build_checkout(
    tmp_path: pathlib.Path,
) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """Sync a checkout, and return another clone, the checkout, and the config."""
    server, other = tmp_path / "server.git", tmp_path / "other"
    checkout = tmp_path / "code" / "flask"
    _git(tmp_path, "init", "--quiet", "--bare", "--initial-branch=main", str(server))
    _git(tmp_path, "clone", "--quiet", server.as_uri(), str(other))
    _git(other, "checkout", "--quiet", "-B", "main")
    for name in ("file", "file2"):
        (other / name).write_text(name, encoding="utf-8")
        _git(other, "add", name)
        _git(other, "commit", "--quiet", "--message", name)
        if name == "file":
            _git(other, "tag", "v1")
    _git(other, "push", "--quiet", "--tags", "origin", "main")
    config = tmp_path / "repos.yaml"
    text = f"{checkout.parent}/:\n  flask:\n    repo: git+{server.as_uri()}\n"
    config.write_text(text, encoding="utf-8")
    cli(["sync", "--all", "--file", str(config)])
    return other, checkout, config


class PreviewFixture(t.NamedTuple):
    """A state of a checkout, and what ``vcspull sync --dry-run`` says of it."""

    test_id: str
    state: str
    working_copy: str
    action: PlanAction
    detail: str


_KEEP = "{branch: main, sync: {drift: keep}}"
_WARN = "{branch: main, sync: {drift: warn}}"
_PRESERVE = "{branch: main, sync: {dirty: preserve}}"
_UPDATE, _SAME = PlanAction.UPDATE, PlanAction.UNCHANGED
_BLOCKED, _ERROR, _CLONE = PlanAction.BLOCKED, PlanAction.ERROR, PlanAction.CLONE

PREVIEW_FIXTURES = [
    PreviewFixture("same", "", "", _SAME, "up to date"),
    PreviewFixture("behind", "behind", "", _UPDATE, "behind by 1"),
    PreviewFixture("ahead", "ahead", "", _SAME, "ahead by 1 (not pushed)"),
    PreviewFixture(
        "diverged", "ahead behind", "", _BLOCKED, "diverged (ahead 1, behind 1)"
    ),
    PreviewFixture(
        "diverged-from-branch",
        "ahead behind",
        "{branch: main}",
        _BLOCKED,
        "diverged (ahead 1, behind 1)",
    ),
    PreviewFixture(
        "dirty", "dirty behind", "", _BLOCKED, "working tree has local changes"
    ),
    PreviewFixture(
        "dirty-preserve",
        "dirty behind",
        _PRESERVE,
        _UPDATE,
        "preserve local changes during update",
    ),
    PreviewFixture("keep", "behind", _KEEP, _SAME, "behind by 1 (drift: keep)"),
    PreviewFixture("warn", "behind", _WARN, _SAME, "behind by 1 (drift: warn)"),
    PreviewFixture("tag", "", "{tag: v1}", _UPDATE, "main → v1"),
    PreviewFixture(
        "no-such-tag", "", "{tag: v9}", _ERROR, "no tag 'v9' as of the last fetch"
    ),
    PreviewFixture(
        "other-branch", "on another branch", "{branch: main}", _UPDATE, "topic → main"
    ),
    PreviewFixture(
        "branch-not-pushed",
        "on another branch",
        "",
        _ERROR,
        "no branch 'topic' on origin as of the last fetch",
    ),
    PreviewFixture(
        "no-branch", "commits on no branch", "", _SAME, "not on a branch (HEAD)"
    ),
    PreviewFixture(
        "no-branch-moved",
        "commits on no branch",
        "{branch: main}",
        _UPDATE,
        'HEAD → main; leaves 1 commit that no branch or tag holds, HEAD "mine"',
    ),
    PreviewFixture(
        "worktree-inside",
        "worktree inside",
        "",
        _BLOCKED,
        "has another checkout inside: trees/fix",
    ),
    PreviewFixture(
        "ignored-worktree-inside",
        "behind, ignored worktree inside",
        "",
        _UPDATE,
        "behind by 1",
    ),
    PreviewFixture(
        "ignored-worktree-inside-preserve",
        "dirty behind, ignored worktree inside",
        _PRESERVE,
        _UPDATE,
        "preserve local changes during update",
    ),
    PreviewFixture(
        "cherry-pick",
        "unfinished cherry-pick",
        "",
        _BLOCKED,
        "cherry-pick in progress",
    ),
    PreviewFixture("missing", "missing", "", _CLONE, "missing"),
    PreviewFixture("empty-folder", "empty folder", "", _CLONE, "empty folder"),
    PreviewFixture(
        "folder",
        "folder with files",
        "",
        _BLOCKED,
        "folder is not empty and not a checkout",
    ),
]


@pytest.mark.parametrize(
    list(PreviewFixture._fields),
    PREVIEW_FIXTURES,
    ids=[fixture.test_id for fixture in PREVIEW_FIXTURES],
)
def test_preview_says_what_sync_does(
    test_id: str,
    state: str,
    working_copy: str,
    action: PlanAction,
    detail: str,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A blocked or failing preview is a sync that fails; ✓ leaves the checkout."""
    other, checkout, config = _build_checkout(tmp_path)
    command = ["sync", "--all", "--file", str(config)]
    _build_state(checkout, other, state)
    if working_copy:
        with config.open("a", encoding="utf-8") as file:
            file.write(f"    working_copy: {working_copy}\n")

    def head() -> tuple[str, str]:
        if not (checkout / ".git").exists():
            return "", ""
        revision = _git(checkout, "rev-parse", "--short=8", "HEAD")
        return revision, _git(checkout, "rev-parse", "--abbrev-ref", "HEAD")

    def fails(*options: str) -> bool:
        try:
            cli([*command, *options, "--exit-on-error"])
        except SystemExit as error:
            return bool(error.code)
        return False

    before = head()
    capsys.readouterr()
    preview_fails = fails("--dry-run", "--fetch", "--show-unchanged", "--json")
    plan = json.loads(capsys.readouterr().out)[0]
    assert plan["detail"] == detail.replace("HEAD", before[0])
    assert plan["action"] == action.value
    assert head() == before

    sync_fails = fails()
    assert sync_fails is (action in {_BLOCKED, _ERROR})
    assert preview_fails is sync_fails
    if action in {_SAME, _BLOCKED, _ERROR}:
        assert head() == before
    elif "dirty behind" not in state or "preserve" in test_id:
        assert head() != before
    output = capsys.readouterr().out
    assert ("no branch or tag holds" in output) is ("no branch or tag" in detail)
    assert ("behind by 1 (drift: warn)" in output) is (test_id == "warn")


@pytest.mark.parametrize(
    ("state", "hint"),
    [
        (
            "dirty",
            "'working_copy: {branch: main, sync: {dirty: preserve}}'",
        ),
        ("ahead behind", "git -C CHECKOUT rebase origin/main"),
        ("folder with files", "CHECKOUT is not a checkout. Move it away"),
        ("on another branch", "This branch has no matching remote branch."),
        ("worktree inside", "Let Git ignore its folder, or move it out of CHECKOUT"),
        ("unfinished cherry-pick", "(cherry-pick in progress): git -C CHECKOUT status"),
    ],
)
def test_failed_sync_says_what_to_do(
    state: str,
    hint: str,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A sync that stops to protect local work names the next step."""
    other, checkout, config = _build_checkout(tmp_path)
    _build_state(checkout, other, state)
    capsys.readouterr()

    cli(["sync", "--all", "--file", str(config)])

    output = capsys.readouterr().err
    assert "✗ Failed syncing flask" in output
    assert hint.replace("CHECKOUT", str(checkout)) in output


def test_failures_go_to_standard_error(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``vcspull sync --all > /dev/null`` in a cron job shows what went wrong."""
    _, checkout, _ = _build_checkout(tmp_path)
    config = write_config(
        tmp_path / "both.yaml",
        f"{checkout.parent}/:\n  flask: git+file://{tmp_path}/server\n"
        f"  gone: git+file://{tmp_path}/gone\n  odd: {tmp_path}/odd\n",
    )

    cli(["sync", "--all", "--file", str(config)])
    output, errors = capsys.readouterr()
    assert "✓ Synced flask" in output
    assert "Failed" not in output
    assert "✗ Failed syncing gone" in errors
    assert "✗ Failed syncing odd: cannot tell whether" in errors
    assert "Synced" not in errors

    cli(["sync", "odd", "nope", "--dry-run", "--file", str(config)])
    output, errors = capsys.readouterr()
    assert "✗ odd" in output
    assert "1 errors (✗)" in output
    assert 'No repo found in config(s) for "nope"' in errors


@pytest.mark.parametrize("reports", [True, False], ids=["progress", "silence"])
def test_a_clone_may_take_long_while_it_reports_progress(
    reports: bool,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The first sync of a large repository could never finish in ten seconds."""
    _, checkout, _ = _build_checkout(tmp_path)
    config = write_config(
        tmp_path / "new.yaml",
        f"{checkout.parent}/: {{new: 'git+file://{tmp_path}/server'}}\n",
    )
    slow = tmp_path / "bin" / "git"
    slow.parent.mkdir()
    progress = "echo receiving >&2" if reports else "true"
    slow.write_text(
        '#!/bin/sh\ncase "$*" in *clone*) for n in 1 2 3 4 5 6; do '
        f"{progress}; sleep 0.7; done;; esac\n"
        f'exec {shutil.which("git")} "$@"\n',
        encoding="utf-8",
    )
    slow.chmod(0o755)
    monkeypatch.setenv("PATH", f"{slow.parent}{os.pathsep}{os.environ['PATH']}")

    cli(["sync", "new", "--timeout", "3", "--file", str(config)])

    output, errors = capsys.readouterr()
    assert ("✓ Synced new" in output) is reports
    assert ("- Timed out new" in errors) is not reports


def test_failed_sync_of_a_shallow_clone_says_how_to_deepen_it(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With ``git.depth``, a server finds a commit only by its whole hash."""
    other, checkout, config = _build_checkout(tmp_path)
    shutil.rmtree(checkout)
    short = _git(other, "rev-parse", "--short=8", "v1")
    with config.open("a", encoding="utf-8") as file:
        file.write(f"    git: {{depth: 1}}\n    working_copy: {{rev: '{short}'}}\n")

    cli(["sync", "--all", "--file", str(config)])

    output = capsys.readouterr().err
    assert f"Revision {short} could not be checked out" in output
    assert f"git -C {checkout} fetch --unshallow --tags" in output
    assert "Select a branch" not in output


@pytest.mark.parametrize("depth", ["", "    git: {depth: 1}\n"])
@pytest.mark.parametrize(
    ("working_copy", "label"),
    [
        ("{branch: docs}", "docs"),
        ("{rev: docs}", "docs"),
        ("{tag: v1}", "HEAD"),
        ("{rev: v1}", "HEAD"),
        ("{commit: HASH}", "HEAD"),
    ],
)
def test_first_clone_checks_out_what_the_config_wants(
    working_copy: str, label: str, depth: str, tmp_path: pathlib.Path
) -> None:
    """``git clone --depth`` left all but the newest commit of ``main`` behind."""
    other, checkout, config = _build_checkout(tmp_path)
    wanted = _git(other, "rev-parse", "v1")
    _git(other, "push", "--quiet", "origin", "v1^{commit}:refs/heads/docs")
    shutil.rmtree(checkout)
    with config.open("a", encoding="utf-8") as file:
        file.write(f"{depth}    working_copy: {working_copy.replace('HASH', wanted)}\n")

    for _ in range(2):
        cli(["sync", "--all", "--exit-on-error", "--file", str(config)])
        assert _git(checkout, "rev-parse", "HEAD") == wanted
        assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == label
    commits = _git(checkout, "log", "--all", "--format=%s").splitlines()
    assert len(commits) == 2
    assert (checkout / ".git" / "shallow").exists() is bool(depth)


def test_worktrees_of_a_shallow_clone(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The clone had neither the tag nor the branch (issue 629)."""
    other, checkout, config = _build_checkout(tmp_path)
    _git(other, "push", "--quiet", "origin", "v1^{commit}:refs/heads/docs")
    shutil.rmtree(checkout)
    with config.open("a", encoding="utf-8") as file:
        file.write(
            "    git: {depth: 1}\n"
            "    worktrees: [{dir: v1, tag: v1}, {dir: docs, branch: docs}]\n"
        )

    cli(["sync", "--all", "--include-worktrees", "--file", str(config)])
    cli(["worktree", "sync", "--file", str(config)])

    assert "✓2 unchanged" in capsys.readouterr().out
    assert not (checkout.parent / "v1" / "file2").exists()
    assert _git(checkout.parent / "docs", "rev-parse", "--abbrev-ref", "HEAD") == "docs"


def test_sync_through_a_symbolic_link(tmp_path: pathlib.Path) -> None:
    """With ``~/code`` on another disk, no repository in it could be synced."""
    other, checkout, config = _build_checkout(tmp_path)
    disk = tmp_path / "disk"
    checkout.parent.rename(disk)
    checkout.parent.symlink_to(disk)
    _build_state(checkout, other, "behind")
    url = _git(other, "remote", "get-url", "origin")
    with config.open("a", encoding="utf-8") as file:
        file.write(f"    worktrees: [{{dir: v1, tag: v1}}]\n  new: git+{url}\n")

    command = ["sync", "--all", "--include-worktrees", "--file", str(config)]
    for _ in range(2):
        cli([*command, "--exit-on-error"])
    assert (disk / "flask" / "theirs").is_file()
    assert (disk / "new" / "theirs").is_file()
    assert (disk / "v1" / "file").is_file()


def test_a_cloned_link_does_not_lead_out_of_the_project(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A project file writes only to its own folder, also through a link it clones."""
    other, _checkout, _config = _build_checkout(tmp_path)
    outside, project = tmp_path / "outside", tmp_path / "project"
    outside.mkdir()
    project.mkdir()
    (other / "link").symlink_to(outside)
    _git(other, "add", "link")
    _git(other, "commit", "--quiet", "--message", "link")
    _git(other, "push", "--quiet", "origin", "main")
    url = _git(other, "remote", "get-url", "origin")
    (project / ".vcspull.yaml").write_text(
        f"./:\n  flask:\n    repo: git+{url}\n"
        "    worktrees: [{dir: flask/link/tree, tag: v1}]\n"
        f"./flask/link/:\n  inner: git+{url}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(project)
    capsys.readouterr()

    cli(["sync", "--all", "--include-worktrees"])

    assert (project / "flask" / "link").is_symlink()
    assert list(outside.iterdir()) == []
    assert "a symbolic link that this sync cloned leads to" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        "worktree sync",
        "worktree sync --dry-run",
        "sync --all --dry-run --include-worktrees",
    ],
)
def test_worktree_checks_have_a_time_limit(
    command: str, tmp_path: pathlib.Path
) -> None:
    """A git command that hung held these up forever, whatever ``--timeout`` said."""
    _other, _checkout, config = _build_checkout(tmp_path)
    with config.open("a", encoding="utf-8") as file:
        file.write("    worktrees: [{dir: v1, tag: v1}]\n")
    git = tmp_path / "bin" / "git"
    git.parent.mkdir()
    git.write_text(
        '#!/bin/sh\ncase "$*" in *"worktree list"*) exec sleep 986;; esac\n'
        f'exec {shutil.which("git")} "$@"\n',
        encoding="utf-8",
    )
    git.chmod(0o755)

    process = subprocess.Popen(
        [
            *(sys.executable, "-c", "from vcspull.cli import cli; cli()"),
            *(*command.split(), "--file", str(config), "--timeout", "1"),
        ],
        env={**os.environ, "PATH": f"{git.parent}{os.pathsep}{os.environ['PATH']}"},
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        output, _error = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)

    assert "✗ tag:v1" in output
    assert "timed out" in output or "no answer within 1 seconds" in output


def _hang(checkout: pathlib.Path) -> None:
    """Make each git command that reads the working tree wait for its hook."""
    hook = checkout.parent / "hook"
    hook.write_text("#!/bin/sh\nsleep 986\n", encoding="utf-8")
    hook.chmod(0o755)
    _git(checkout, "config", "core.fsmonitor", str(hook))


@pytest.mark.parametrize("command", ["sync --dry-run --all --show-unchanged", "status"])
def test_one_bad_checkout_does_not_hide_the_others(
    command: str,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A preview was lost to a file in the way, and waited for a hung git forever."""
    _other, checkout, config = _build_checkout(tmp_path)
    hung, unreadable = checkout.parent / "hung", checkout.parent / "unreadable"
    shutil.copytree(checkout, hung)
    _hang(hung)
    (checkout.parent / "file").write_text("", encoding="utf-8")
    unreadable.mkdir()
    url = _git(checkout, "remote", "get-url", "origin")
    with config.open("a", encoding="utf-8") as lines:
        for name in ("hung", "file", "unreadable"):
            lines.write(f"  {name}: git+{url}\n")
    capsys.readouterr()

    unreadable.chmod(0)
    try:
        cli([*command.split(), "--json", "--timeout", "1", "--file", str(config)])
    finally:
        unreadable.chmod(0o755)

    *rows, _summary = json.loads(capsys.readouterr().out)
    says = {row["name"]: json.dumps(row) for row in rows}
    assert list(says) == ["flask", "hung", "file", "unreadable"]
    assert "no answer within 1 seconds" in says["hung"]
    assert "no answer" not in says["flask"]
    if command != "status":
        assert "up to date" in says["flask"]
        assert "a file is in the way" in says["file"]
        assert "Permission denied" in says["unreadable"] or os.geteuid() == 0
    processes = subprocess.run(
        ["ps", "-A", "-o", "args="], capture_output=True, text=True, check=True
    ).stdout
    assert "sleep 986" not in processes


@pytest.mark.parametrize("jobs", [1, 3])
def test_dry_run_asks_as_many_servers_at_once_as_jobs(
    jobs: int,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--jobs`` limits the load on a server, and the preview went past it."""
    _other, checkout, config = _build_checkout(tmp_path)
    url = _git(checkout, "remote", "get-url", "origin")
    with config.open("a", encoding="utf-8") as lines:
        for name in "abcde":
            shutil.copytree(checkout, checkout.parent / name)
            lines.write(f"  {name}: git+{url}\n")
    lock, running, peak = threading.Lock(), 0, 0

    def fetch(*args: object, **kwargs: object) -> tuple[bool, None]:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.1)
        with lock:
            running -= 1
        return True, None

    monkeypatch.setattr(sys.modules[sync.__module__], "_maybe_fetch", fetch)
    options = ["--dry-run", "--fetch", "--jobs", str(jobs)]
    cli(["sync", "--all", *options, "--file", str(config)])
    assert peak == jobs


def test_sync_clones_into_an_empty_folder_of_a_checkout(
    tmp_path: pathlib.Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """Before a clone, git would answer for the checkout around the folder."""
    _, checkout, config = _build_checkout(tmp_path)
    shutil.copytree(checkout / ".git", checkout.parent / ".git")
    shutil.rmtree(checkout)
    checkout.mkdir()
    capfd.readouterr()

    cli(["sync", "--all", "--file", str(config)])
    assert "Synced flask → " in (out := capfd.readouterr().out)
    assert "(cloned)" in out


def test_sync_says_what_it_did(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``✓ Synced`` looked the same for a moved, a current, and a detached checkout."""
    other, checkout, config = _build_checkout(tmp_path)
    assert "→ ~/" not in (out := capsys.readouterr().out)
    assert out.splitlines()[-3].endswith("(cloned)")

    def sync_line() -> str:
        cli(["sync", "--all", "--file", str(config)])
        lines = capsys.readouterr().out.splitlines()
        return next(line for line in lines if line.startswith("✓"))

    assert sync_line().endswith("(up to date)")

    old = _git(checkout, "rev-parse", "--short=8", "HEAD")
    _build_state(checkout, other, "behind")
    line = sync_line()
    new = _git(checkout, "rev-parse", "--short=8", "HEAD")
    assert line.endswith(f"({old} → {new})")

    _git(checkout, "checkout", "--quiet", "--detach")
    assert sync_line().endswith(f"(not on a branch, so left at {new})")

    with config.open("a", encoding="utf-8") as lines:
        lines.write("    working_copy: {branch: main, sync: {drift: keep}}\n")
    assert sync_line().endswith("(left as it was, drift: keep)")

    cli(["sync", "--all", "--json", "--file", str(config)])
    event = json.loads(capsys.readouterr().out)[0]
    assert event["revision"] == _git(checkout, "rev-parse", "HEAD")
    assert event["previous_revision"] == event["revision"]
    assert "changes" not in event


def test_sync_says_what_else_it_changed(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A new URL for a remote, or thrown away work, was called "up to date"."""
    other, checkout, config = _build_checkout(tmp_path)
    old = _git(other, "remote", "get-url", "origin")
    new = (tmp_path / "moved").as_uri()
    _git(tmp_path, "clone", "--quiet", "--bare", old, str(tmp_path / "moved"))
    config.write_text(
        f"{checkout.parent}/:\n  flask:\n    repo: git+{new}\n"
        "    working_copy: {branch: main, sync: {dirty: discard}}\n",
        encoding="utf-8",
    )
    (checkout / "file").write_text("changed", encoding="utf-8")
    capsys.readouterr()

    cli(["sync", "--all", "--yes", "--file", str(config)])
    what = f"(changed origin from {old} to {new}; discarded local changes)"
    assert what in capsys.readouterr().out

    (checkout / "file").write_text("changed", encoding="utf-8")
    cli(["sync", "--all", "--yes", "--json", "--file", str(config)])
    event = json.loads(capsys.readouterr().out)[0]
    assert event["changes"] == ["discarded local changes"]


def test_advice_for_another_branch_and_another_remote(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The advice rebased the branch that was checked out, or named no remedy."""
    other, checkout, config = _build_checkout(tmp_path)
    text = config.read_text(encoding="utf-8")
    _git(other, "push", "--quiet", "origin", "main:docs")
    _git(checkout, "fetch", "--quiet")

    def advice(working_copy: str) -> str:
        config.write_text(f"{text}{working_copy}", encoding="utf-8")
        capsys.readouterr()
        cli(["sync", "--all", "--file", str(config)])
        return capsys.readouterr().err

    _git(checkout, "checkout", "--quiet", "docs")
    _build_state(checkout, other, "ahead behind")
    _git(other, "push", "--quiet", "origin", "main:docs")
    _git(checkout, "checkout", "--quiet", "main")
    error = advice("    working_copy: {branch: docs}\n")
    assert "docs and origin/docs have diverged." in error
    assert f"git -C {checkout} rebase origin/docs docs\n" in error

    _git(checkout, "checkout", "--quiet", "-b", "mine", "docs")
    _git(checkout, "branch", "--quiet", "--set-upstream-to", "origin/main")
    error = advice("")
    assert "mine and origin/main have diverged." in error
    assert f"git -C {checkout} rebase origin/main\n" in error

    _git(checkout, "checkout", "--quiet", "main")
    _git(checkout, "remote", "add", "fork", str(tmp_path / "gone"))
    command = f"git -C {checkout} config remote.fork.skipFetchAll true"
    assert command in advice("")
    cli(["sync", "--all", "--dry-run", "--fetch", "--file", str(config)])
    assert "could not fetch fork" in capsys.readouterr().out
    _git(checkout, "config", "remote.fork.skipFetchAll", "true")
    assert advice("") == ""


def test_repository_without_commits(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An empty repository clones, and then every command blamed its branch."""
    server = tmp_path / "server"
    _git(tmp_path, "init", "--quiet", "--bare", str(server))
    config = tmp_path / "repos.yaml"
    config.write_text(
        f"{tmp_path}/code/:\n  new: git+{server.as_uri()}\n", encoding="utf-8"
    )
    cli(["sync", "--all", "--file", str(config)])
    output = capsys.readouterr().err
    assert "→ The repository had no commits when it was cloned." in output
    assert f"git -C {tmp_path}/code/new pull" in output
    assert "remote branch" not in output
    for command in (["status"], ["sync", "--all", "--dry-run"]):
        cli([*command, "--file", str(config)])
        assert "no commits yet" in capsys.readouterr().out


@pytest.mark.parametrize("option", ["--jobs=1", "--json", "--dry-run --long"])
def test_password_in_a_url_is_neither_printed_nor_logged(
    option: str, tmp_path: pathlib.Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """The output of a sync ends up in CI logs, and the debug log in ``/tmp``."""
    config, log = tmp_path / "repos.yaml", tmp_path / "debug.log"
    url = "git+https://me:hunter2@127.0.0.1:9/flask.git"
    config.write_text(f"{tmp_path}/code/:\n  flask: {url}\n", encoding="utf-8")

    command = ["--log-level", "debug", "sync", "--all", "--file", str(config)]
    cli([*command, "--log-file", str(log), *option.split()])

    captured = capfd.readouterr()
    assert "https://me:***@127.0.0.1:9/flask.git" in captured.out
    text = captured.out + captured.err
    if "--dry-run" not in option:
        assert "https://me:***@" in log.read_text(encoding="utf-8")
        assert log.stat().st_mode & 0o077 == 0
        text += log.read_text(encoding="utf-8")
    assert "hunter2" not in text


def test_sync_that_leaves_commits_behind_names_them(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The JSON has each commit that no branch holds, and the text a command."""
    other, checkout, config = _build_checkout(tmp_path)
    _build_state(checkout, other, "commits on no branch")
    left = _git(checkout, "rev-parse", "HEAD")
    with config.open("a", encoding="utf-8") as file:
        file.write("    working_copy: {branch: main}\n")
    capsys.readouterr()

    cli(["sync", "--all", "--file", str(config), "--json"])
    [event, _summary] = json.loads(capsys.readouterr().out)
    assert event["left_commits"] == [left]

    _git(checkout, "checkout", "--quiet", left)
    cli(["sync", "--all", "--file", str(config)])
    output = capsys.readouterr().out
    assert f"To keep it: git -C {checkout} branch NAME {left[:8]}" in output


@pytest.mark.parametrize(
    ("arguments", "code", "message"),
    [
        (["--all", "--offline"], 2, "only a plan can use --offline: add --dry-run"),
        (["--all", "--long", "--fetch"], 2, "only a plan can use --fetch, --long"),
        (["--json"], 2, "nothing selected"),
        (["nope", "--dry-run", "--exit-on-error"], 1, "No repo found in config(s) for"),
    ],
    ids=["offline-sync", "plan-options", "json-without-terms", "unmatched-preview"],
)
def test_sync_options_that_end_in_an_error(
    arguments: list[str],
    code: int,
    message: str,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An option that cannot do what it says stops the command."""
    config = tmp_path / "repos.yaml"
    config.write_text("~/code/: {flask: git+https://e.com/f}\n", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        cli(["sync", *arguments, "--file", str(config)])
    assert error.value.code == code
    captured = capsys.readouterr()
    assert message in captured.out + captured.err


@pytest.mark.parametrize("name", ["git", "httpx", "svn-tools", "hg"])
def test_sync_selects_a_name_that_looks_like_a_url(
    name: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A repository may be called what a URL starts with."""
    config = tmp_path / "repos.yaml"
    config.write_text(
        f"~/code/:\n  {name}: git+https://e.com/x\n  flask: git+https://e.com/f\n",
        encoding="utf-8",
    )
    cli(["sync", name, "--dry-run", "--json", "--file", str(config)])
    [plan, _summary] = json.loads(capsys.readouterr().out)
    assert plan["name"] == name


def test_preview_of_a_tag_that_a_fetch_may_bring(git_repo: GitSync) -> None:
    """Without --fetch, a tag that is not here yet is not an error."""
    repo: t.Any = {
        "name": "flask",
        "path": str(git_repo.path),
        "url": git_repo.url,
        "vcs": "git",
        "working_copy": {"tag": "v9"},
    }
    plan = _build_plan_entry(repo, config=SyncPlanConfig(fetch=False, offline=False))
    assert plan.action is PlanAction.UPDATE
    assert plan.detail == "no tag 'v9' as of the last fetch; sync fetches first"


def test_sync_sets_git_terminal_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify sync() sets GIT_TERMINAL_PROMPT=0 to prevent credential hangs."""
    # Remove GIT_TERMINAL_PROMPT if already set so setdefault takes effect
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)

    sync(
        repo_patterns=[],
        config=None,
        workspace_root=None,
        dry_run=False,
        output_json=False,
        output_ndjson=False,
        color="never",
        exit_on_error=False,
        show_unchanged=False,
        summary_only=False,
        long_view=False,
        relative_paths=False,
        fetch=False,
        offline=False,
        verbosity=0,
        sync_all=False,
        # No parser and no --all means sync() returns early, but env is set first
    )

    assert os.environ.get("GIT_TERMINAL_PROMPT") == "0"


class RemoteChangeFixture(t.NamedTuple):
    """A checkout of ``old`` and the entry it is previewed with."""

    test_id: str
    entry: str
    prepare: list[list[str]]
    preview: list[str]
    action: str
    detail: str
    changes_remotes: bool


REMOTE_CHANGE_FIXTURES = [
    RemoteChangeFixture(
        test_id="same-url",
        entry="{repo: 'git+OLD'}",
        prepare=[],
        preview=[],
        action="unchanged",
        detail="up to date",
        changes_remotes=False,
    ),
    RemoteChangeFixture(
        test_id="new-url",
        entry="{repo: 'git+NEW'}",
        prepare=[],
        preview=[],
        action="update",
        detail="change origin from OLD to NEW",
        changes_remotes=True,
    ),
    RemoteChangeFixture(
        test_id="old-url-is-dead",
        entry="{repo: 'git+NEW'}",
        prepare=[["remote", "set-url", "origin", "file:///nonexistent"]],
        preview=["--fetch"],
        action="update",
        detail="change origin from file:///nonexistent to NEW",
        changes_remotes=True,
    ),
    RemoteChangeFixture(
        test_id="added-remote",
        entry="{repo: 'git+OLD', remotes: {fork: 'git+NEW'}}",
        prepare=[],
        preview=[],
        action="update",
        detail="add remote fork NEW",
        changes_remotes=True,
    ),
    RemoteChangeFixture(
        test_id="target-on-added-remote",
        entry=(
            "{repo: 'git+OLD', remotes: {fork: 'git+NEW'}, "
            "working_copy: {remote: fork, branch: topic}}"
        ),
        prepare=[],
        preview=[],
        action="update",
        detail=(
            "add remote fork NEW; no branch 'topic' on fork as of the last fetch; "
            "sync fetches first"
        ),
        changes_remotes=True,
    ),
    RemoteChangeFixture(
        test_id="push-url",
        entry=(
            "{repo: 'git+OLD', "
            "remotes: {origin: {fetch_url: 'git+OLD', push_url: 'git+NEW'}}}"
        ),
        prepare=[],
        preview=[],
        action="update",
        detail="change push URL of origin from OLD to NEW",
        changes_remotes=True,
    ),
    RemoteChangeFixture(
        test_id="push-url-set-in-the-checkout",
        entry="{repo: 'git+OLD'}",
        prepare=[["remote", "set-url", "--push", "origin", "no_push"]],
        preview=[],
        action="unchanged",
        detail="up to date",
        changes_remotes=False,
    ),
    RemoteChangeFixture(
        test_id="push-url-that-repeats-the-old-url",
        entry="{repo: 'git+NEW'}",
        prepare=[["config", "remote.origin.pushurl", "OLD"]],
        preview=[],
        action="update",
        detail="change origin from OLD to NEW",
        changes_remotes=True,
    ),
    RemoteChangeFixture(
        test_id="stored-before-insteadof",
        entry="{repo: 'git+OLD'}",
        prepare=[["config", "url.ssh://mirror/.insteadOf", "file:///"]],
        preview=[],
        action="unchanged",
        detail="up to date",
        changes_remotes=False,
    ),
    RemoteChangeFixture(
        test_id="ahead",
        entry="{repo: 'git+NEW'}",
        prepare=[["commit", "--allow-empty", "--message", "local"]],
        preview=[],
        action="update",
        detail="change origin from OLD to NEW",
        changes_remotes=True,
    ),
    RemoteChangeFixture(
        test_id="preserve-local-changes",
        entry=f"{{repo: 'git+NEW', working_copy: {_PRESERVE}}}",
        prepare=[["rm", "--cached", "--quiet", "file"]],
        preview=[],
        action="update",
        detail=("change origin from OLD to NEW; preserve local changes during update"),
        changes_remotes=True,
    ),
    RemoteChangeFixture(
        test_id="abort-on-local-changes",
        entry="{repo: 'git+NEW'}",
        prepare=[["rm", "--cached", "--quiet", "file"]],
        preview=[],
        action="blocked",
        detail="working tree has local changes",
        changes_remotes=False,
    ),
    RemoteChangeFixture(
        test_id="drift-keep",
        entry=f"{{repo: 'git+NEW', working_copy: {_KEEP}}}",
        prepare=[],
        preview=[],
        action="unchanged",
        detail="up to date (drift: keep)",
        changes_remotes=False,
    ),
    RemoteChangeFixture(
        test_id="drift-warn",
        entry=f"{{repo: 'git+NEW', working_copy: {_WARN}}}",
        prepare=[],
        preview=[],
        action="unchanged",
        detail="up to date (drift: warn)",
        changes_remotes=False,
    ),
]


@pytest.mark.parametrize(
    list(RemoteChangeFixture._fields),
    REMOTE_CHANGE_FIXTURES,
    ids=[fixture.test_id for fixture in REMOTE_CHANGE_FIXTURES],
)
def test_dry_run_plans_the_remotes_that_sync_changes(
    test_id: str,
    entry: str,
    prepare: list[list[str]],
    preview: list[str],
    action: str,
    detail: str,
    changes_remotes: bool,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The preview names each remote URL that the real run then writes."""
    old, new = tmp_path / "old", tmp_path / "new"
    checkout = tmp_path / "code" / "flask"
    identity = ["-c", "user.name=a", "-c", "user.email=a@example.com"]

    def git(path: pathlib.Path, *args: str) -> str:
        command = ["git", "-C", str(path), *identity, *args]
        return subprocess.run(
            command, check=True, capture_output=True, text=True
        ).stdout

    def remote_urls() -> dict[str, str]:
        lines = git(checkout, "config", "--get-regexp", r"^remote\..*url$")
        urls = dict(line.split(" ", 1) for line in lines.splitlines())
        return {
            key: url
            for name in {key.rpartition(".")[0] for key in urls}
            for key, url in (
                (f"{name}.url", urls[f"{name}.url"]),
                (f"{name}.pushurl", urls.get(f"{name}.pushurl", urls[f"{name}.url"])),
            )
        }

    def with_urls(text: str) -> str:
        return text.replace("OLD", old.as_uri()).replace("NEW", new.as_uri())

    old.mkdir()
    git(old, "init", "--quiet", "--initial-branch=main")
    (old / "file").write_text("content\n", encoding="utf-8")
    git(old, "add", "file")
    git(old, "commit", "--quiet", "--message", "first")
    git(tmp_path, "clone", "--quiet", old.as_uri(), str(new))
    git(new, "branch", "topic")
    config = tmp_path / "repos.yaml"

    def configure(entry: str) -> list[str]:
        config.write_text(
            f"{checkout.parent}/:\n  flask: {with_urls(entry)}\n", encoding="utf-8"
        )
        return ["sync", "--all", "--file", str(config)]

    cli(configure("{repo: 'git+OLD'}"))
    for args in prepare:
        git(checkout, *map(with_urls, args))
    before = remote_urls()
    command = configure(entry)
    capsys.readouterr()

    cli([*command, "--dry-run", "--show-unchanged", "--json", *preview])
    plan = json.loads(capsys.readouterr().out)[0]
    assert (plan["action"], plan["detail"]) == (action, with_urls(detail))
    cli([*command, "--dry-run", "--show-unchanged", *preview])
    assert with_urls(detail) in capsys.readouterr().out
    assert remote_urls() == before

    cli(command)
    assert (remote_urls() != before) is changes_remotes
    if "no_push" not in str(prepare) and "pushurl" in str(prepare):
        assert set(remote_urls().values()) == {new.as_uri()}


@pytest.mark.parametrize("command", ["sync", "worktree sync"])
@pytest.mark.parametrize("url", ["the same", "another"])
def test_sync_keeps_the_push_url_of_the_checkout(
    command: str,
    url: str,
    tmp_path: pathlib.Path,
) -> None:
    """Pushes went to the configured URL again, or around ``pushInsteadOf``."""
    old, new = tmp_path / "old", tmp_path / "new"

    def git(path: pathlib.Path, *args: str) -> str:
        identity = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
        return subprocess.run(
            ["git", "-C", str(path), *identity, *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    old.mkdir()
    git(old, "init", "--quiet", "--initial-branch=main")
    git(old, "commit", "--quiet", "--allow-empty", "--message", "first")
    git(old, "tag", "v1")
    git(tmp_path, "clone", "--quiet", old.as_uri(), str(new))
    config = tmp_path / "repos.yaml"

    def configure(remote: pathlib.Path) -> None:
        config.write_text(
            f"{tmp_path}/code/:\n"
            f"  set: {{repo: 'git+{remote.as_uri()}',"
            " worktrees: [{dir: set-v1, tag: v1}]}\n"
            f"  rewritten: {{repo: 'git+{remote.as_uri()}',"
            " worktrees: [{dir: rewritten-v1, tag: v1}]}\n",
            encoding="utf-8",
        )

    configure(old)
    cli(["sync", "--all", "--file", str(config)])
    by_hand, rewritten = tmp_path / "code" / "set", tmp_path / "code" / "rewritten"
    git(by_hand, "remote", "set-url", "--push", "origin", "no_push")
    git(rewritten, "config", "url.ssh://git@host/.pushInsteadOf", "file:///")

    configure(new if url == "another" else old)
    cli([*command.split(), "*", "--file", str(config)])

    assert git(by_hand, "remote", "get-url", "--push", "origin") == "no_push"
    pushes_to = git(rewritten, "remote", "get-url", "--push", "origin")
    assert pushes_to.startswith("ssh://git@host/")


@skip_if_hg_missing
def test_dry_run_plans_a_new_mercurial_url(
    create_hg_remote_repo: CreateRepoFn,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Mercurial calls its main remote ``default``, and ``sync`` rewrites it too."""
    old = create_hg_remote_repo(
        remote_repos_path=tmp_path,
        remote_repo_name="old",
        remote_repo_post_init=hg_remote_repo_single_commit_post_init,
    )
    new = tmp_path / "new"
    subprocess.run(["hg", "clone", "--quiet", str(old), str(new)], check=True)
    config = tmp_path / "repos.yaml"
    command = ["sync", "--all", "--file", str(config)]

    config.write_text(
        f"{tmp_path}/code/:\n  docs: hg+{old.as_uri()}\n", encoding="utf-8"
    )
    cli(command)
    cli([*command, "--dry-run"])
    assert "All repositories are up to date." in capsys.readouterr().out

    config.write_text(
        f"{tmp_path}/code/:\n  docs: hg+{new.as_uri()}\n", encoding="utf-8"
    )
    cli([*command, "--dry-run"])
    change = f"change default from {old.as_uri()} to {new.as_uri()}"
    assert change in capsys.readouterr().out
    cli(command)
    cli([*command, "--dry-run"])
    assert "All repositories are up to date." in capsys.readouterr().out
    checkout = str(tmp_path / "code" / "docs")
    paths = subprocess.run(
        ["hg", "-R", checkout, "paths"], check=True, capture_output=True, text=True
    ).stdout
    assert old.as_uri() not in paths, "pushes still go to the old URL"


def _hg(path: pathlib.Path, *args: str) -> str:
    """Run Mercurial as a user of its own, and return the output."""
    command = ["hg", "-R", str(path), "--config", "ui.username=a", *args]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


@skip_if_hg_missing
@pytest.mark.parametrize(
    ("state", "action", "detail", "synced"),
    [
        ("behind", _UPDATE, "behind by 1", True),
        ("ahead", _SAME, "ahead by 1 (not pushed)", True),
        ("ahead behind", _BLOCKED, "diverged (ahead 1, behind 1)", False),
        ("pulled", _UPDATE, "newest is", True),
    ],
)
def test_preview_asks_the_mercurial_server(
    state: str,
    action: PlanAction,
    detail: str,
    synced: bool,
    create_hg_remote_repo: CreateRepoFn,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--fetch`` skipped Mercurial, and called every checkout up to date."""
    server = create_hg_remote_repo(
        remote_repos_path=tmp_path,
        remote_repo_name="server",
        remote_repo_post_init=hg_remote_repo_single_commit_post_init,
    )
    checkout = tmp_path / "code" / "docs"
    config = tmp_path / "repos.yaml"
    config.write_text(
        f"{checkout.parent}/:\n  docs: hg+{server.as_uri()}\n", encoding="utf-8"
    )
    command = ["sync", "--all", "--json", "--file", str(config)]
    cli(command)
    for path, applies in (
        (server, state in {"behind", "ahead behind", "pulled"}),
        (checkout, "ahead" in state),
    ):
        if applies:
            (path / "more").write_text(path.name, encoding="utf-8")
            _hg(path, "commit", "--quiet", "--addremove", "--message", "more")
    if state == "pulled":
        _hg(checkout, "pull", "--quiet")
        capsys.readouterr()
        cli(["status", "--file", str(config)])
        assert capsys.readouterr().out.startswith("~ docs: at ")
    capsys.readouterr()

    cli([*command, "--dry-run", "--fetch", "--show-unchanged"])
    plan = json.loads(capsys.readouterr().out)[0]
    assert plan["action"] == action.value
    assert detail in plan["detail"]

    cli(command)
    assert (json.loads(capsys.readouterr().out)[0]["status"] == "synced") is synced
    if not synced:
        cli(["sync", "--all", "--file", str(config)])
        assert f"hg -R {checkout} merge" in capsys.readouterr().err


@skip_if_hg_missing
@pytest.mark.parametrize("rev", ["v1", "docs", "default", "default~1", "nothing"])
def test_mercurial_rev_names_a_tag_or_a_branch(
    rev: str,
    create_hg_remote_repo: CreateRepoFn,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``rev: v1`` stayed at the newest changeset, and sync said that all was well."""
    server = create_hg_remote_repo(
        remote_repos_path=tmp_path,
        remote_repo_name="server",
        remote_repo_post_init=hg_remote_repo_single_commit_post_init,
    )
    _hg(server, "tag", "--rev", "0", "v1")
    _hg(server, "branch", "docs")
    (server / "more").write_text("more", encoding="utf-8")
    _hg(server, "commit", "--addremove", "--message", "docs")
    _hg(server, "update", "default")
    checkout = tmp_path / "code" / "docs"
    config = tmp_path / "repos.yaml"
    config.write_text(
        f"{checkout.parent}/:\n  docs:\n    repo: hg+{server.as_uri()}\n"
        f"    working_copy: {{rev: {rev}}}\n",
        encoding="utf-8",
    )

    cli(["sync", "--all", "--file", str(config)])

    error = capsys.readouterr().err
    if rev == "nothing":
        assert "Revision nothing could not be checked out" in error
        assert f"hg -R {checkout} branches" in error
        return
    assert not error
    at = _hg(checkout, "log", "--rev", ".", "--template", "{node}")
    assert at == _hg(server, "log", "--rev", rev, "--template", "{node}")
    cli(["status", "--file", str(config)])
    assert "✓ docs: up to date" in capsys.readouterr().out


@skip_if_svn_missing
def test_preview_of_a_subversion_checkout(
    create_svn_remote_repo: CreateRepoFn,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The preview promised to update local changes, and hid a switch."""
    server = create_svn_remote_repo(
        remote_repos_path=tmp_path, remote_repo_name="server"
    ).as_uri()
    trunk, feature = f"{server}/trunk", f"{server}/feature"
    for command in (["mkdir", trunk], ["copy", trunk, feature]):
        subprocess.run(["svn", *command, "-q", "-m", "x"], check=True)
    checkout = tmp_path / "code" / "docs"
    config = tmp_path / "repos.yaml"

    def run(url: str, *args: str) -> str:
        config.write_text(f"{checkout.parent}/:\n  docs: svn+{url}\n", encoding="utf-8")
        capsys.readouterr()
        cli([*args, "--file", str(config)])
        return "".join(capsys.readouterr())

    run(trunk, "sync", "--all")
    assert run(trunk, "status").startswith("✓ docs: r2; server not checked")

    change = f"switch from {trunk} to {feature}"
    assert run(feature, "status").startswith("~ docs: ")
    assert change in run(feature, "status")
    assert change in run(feature, "sync", "--all", "--dry-run")
    run(feature, "sync", "--all")
    assert change not in run(feature, "status")
    assert f"(switched from {feature} to {trunk})" in run(trunk, "sync", "--all")
    run(feature, "sync", "--all")

    (checkout / "mine").write_text("mine", encoding="utf-8")
    assert "⚠ docs" in run(feature, "sync", "--all", "--dry-run")
    output = run(feature, "sync", "--all")
    assert "Commit or revert them" in output
    assert "svn status" in output

    shutil.rmtree(checkout / ".svn")
    for found, says in (("", "not a checkout"), (".git", "contains a git checkout")):
        if found:
            _git(checkout, "init", "--quiet")
        before = sorted(checkout.iterdir())
        assert says in run(feature, "sync", "--all")
        assert sorted(checkout.iterdir()) == before, "svn checked out into the folder"


def _add_inner_checkout(checkout: pathlib.Path, folder: str) -> pathlib.Path:
    """Put a checkout in a folder of another one, and return its folder."""
    inner = checkout / folder
    if "mercurial" in folder:
        (inner / ".hg").mkdir(parents=True)
        (inner / ".hg" / "requires").write_text("", encoding="utf-8")
    else:
        _git(checkout, "init", "--quiet", str(inner))
    return inner


@pytest.mark.parametrize("folder", ["untracked", "deep/mercurial"])
def test_plan_finds_a_checkout_that_sync_stops_at(
    folder: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git may remove or overwrite a checkout in a folder that it does not ignore."""
    _other, checkout, config = _build_checkout(tmp_path)
    inner = _add_inner_checkout(checkout, folder)
    command = ["sync", "--all", "--file", str(config)]
    capsys.readouterr()

    cli([*command, "--dry-run"])
    assert f"has another checkout inside: {folder}\n" in capsys.readouterr().out

    cli(command)
    assert f"{inner} is a checkout inside this one" in capsys.readouterr().err


@pytest.mark.parametrize("folder", ["ignored/git", "ignored/mercurial"])
def test_sync_works_around_a_checkout_in_an_ignored_folder(
    folder: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Agents and build tools keep checkouts in folders that Git ignores."""
    other, checkout, config = _build_checkout(tmp_path)
    (checkout / ".git" / "info" / "exclude").write_text("ignored/\n", encoding="utf-8")
    inner = _add_inner_checkout(checkout, folder)
    (inner / "work").write_text("mine", encoding="utf-8")
    _build_state(checkout, other, "behind")
    command = ["sync", "--all", "--file", str(config)]
    capsys.readouterr()

    cli([*command, "--dry-run", "--fetch"])
    assert "~ flask" in capsys.readouterr().out

    cli(command)
    assert "✓ Synced flask" in capsys.readouterr().out
    assert (checkout / "theirs").exists()
    assert (inner / "work").read_text(encoding="utf-8") == "mine"


def test_sync_updates_around_a_broken_submodule(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One submodule that Git cannot get kept the others, and later updates, out."""
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    other, checkout, config = _build_checkout(tmp_path)
    remotes = {name: tmp_path / name for name in ("good", "moved")}
    for name, remote in remotes.items():
        _git(tmp_path, "clone", "--quiet", str(other), str(remote))
        _git(other, "submodule", "--quiet", "add", remote.as_uri(), name)
    revision = _git(other, "rev-parse", "HEAD")
    gitlink = f"160000,{revision},without-url"
    _git(other, "update-index", "--add", "--cacheinfo", gitlink)
    _git(other, "commit", "--quiet", "--message", "submodules")
    _git(other, "push", "--quiet", "origin", "main")
    remotes["moved"].rename(tmp_path / "elsewhere")
    command = ["sync", "--all", "--file", str(config)]
    capsys.readouterr()

    for _ in range(2):
        cli(command)
        out, err = capsys.readouterr()
        assert "✗ Failed syncing flask: submodule-update" in out + err
        assert "moved" in out + err
        assert (checkout / "good" / "file").exists()

    (tmp_path / "elsewhere").rename(remotes["moved"])
    cli(command)
    assert "✓ Synced flask" in capsys.readouterr().out
    assert (checkout / "moved" / "file").exists()
    assert _git(checkout, "status", "--short") == ""


def test_discard_stops_at_a_checkout_in_an_ignored_folder(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Discarding may drop the rule that ignores the folder, and then delete it."""
    _other, checkout, config = _build_checkout(tmp_path)
    with config.open("a", encoding="utf-8") as file:
        file.write("    working_copy: {branch: main, sync: {dirty: discard}}\n")
    (checkout / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    inner = _add_inner_checkout(checkout, "ignored/mercurial")
    command = ["sync", "--all", "--file", str(config)]
    capsys.readouterr()

    cli([*command, "--dry-run"])
    detail = "has another checkout inside: ignored/mercurial\n"
    assert detail in capsys.readouterr().out

    cli([*command, "--yes"])
    assert "discarding local changes could delete it" in capsys.readouterr().err
    assert (inner / ".hg").exists()

    (checkout / ".gitignore").unlink()
    (checkout / ".git" / "info" / "exclude").write_text("ignored/\n", encoding="utf-8")
    cli([*command, "--dry-run"])
    assert detail not in capsys.readouterr().out


def test_plan_gives_a_large_checkout_time(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limit for a silent sync made healthy, large checkouts errors in a plan."""
    _other, checkout, config = _build_checkout(tmp_path)
    _hang(checkout)
    hook = checkout.parent / "hook"
    hook.write_text("#!/bin/sh\nsleep 1.2\n", encoding="utf-8")
    module = sys.modules["vcspull.cli.sync"]
    monkeypatch.setattr(module, "_DEFAULT_REPO_TIMEOUT_SECONDS", 1)
    capsys.readouterr()

    arguments = ["sync", "--dry-run", "--all", "--show-unchanged", "--file"]
    cli([*arguments, str(config)])
    assert "no answer" not in capsys.readouterr().out

    cli([*arguments, str(config), "--timeout", "1"])
    assert "no answer within 1 seconds" in capsys.readouterr().out


def test_ssh_url_of_the_git_user_syncs(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GitHub shows ``ssh://git@…`` URLs, which ``sync`` could not place."""
    other, _checkout, _config = _build_checkout(tmp_path)
    ssh = tmp_path / "ssh"
    ssh.write_text(
        '#!/bin/sh\nfor last; do :; done\nexec sh -c "$last"\n', encoding="utf-8"
    )
    ssh.chmod(0o755)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(ssh))
    config = tmp_path / "ssh.yaml"
    url = f"ssh://git@example.org{tmp_path / 'server.git'}"
    config.write_text(f"{tmp_path}/new/:\n  flask: {url}\n", encoding="utf-8")

    cli(["sync", "--all", "--file", str(config)])

    cloned = tmp_path / "new" / "flask"
    assert _git(cloned, "rev-parse", "HEAD") == _git(other, "rev-parse", "HEAD")
    capsys.readouterr()
    cli(["status", "--file", str(config)])
    assert "flask: up to date\n" in capsys.readouterr().out


def test_status_says_when_the_url_names_no_vcs(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Status promised a new origin that ``sync`` then refused to write."""
    _other, _checkout, config = _build_checkout(tmp_path)
    text = f"{tmp_path}/code/:\n  flask: ssh://me@example.org/flask\n"
    config.write_text(text, encoding="utf-8")
    capsys.readouterr()

    cli(["status", "--file", str(config)])

    output = capsys.readouterr().out
    assert "cannot tell whether ssh://me@example.org/flask is Git" in output
    assert "sync will" not in output


@pytest.mark.parametrize("command", ["sync --all --include-worktrees", "worktree sync"])
def test_missing_worktree_branch_is_named(
    command: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The line held a git command and ``fatal: Needed a single revision``."""
    _other, _checkout, config = _build_checkout(tmp_path)
    with config.open("a", encoding="utf-8") as file:
        file.write("    worktrees: [{dir: ../topic, branch: topic}]\n")
    capsys.readouterr()

    with contextlib.suppress(SystemExit):
        cli([*command.split(), "--file", str(config)])

    output = capsys.readouterr()
    assert "(Branch 'topic' not found in repository at " in output.out + output.err
    assert "rev-parse" not in output.out + output.err


_LOCKED = "git@example.org: Permission denied (publickey)."
_UNKNOWN = "Host key verification failed."
_WORKING_SSH = '#!/bin/sh\nfor last; do :; done\nexec sh -c "$last"\n'


def _ssh_repos(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    error: str,
    *,
    vcs: str = "git",
) -> pathlib.Path:
    """Return a config with checkouts whose server now answers with *error*."""
    ssh = tmp_path / "ssh"
    ssh.write_text(_WORKING_SSH, encoding="utf-8")
    ssh.chmod(0o755)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(ssh))
    config = tmp_path / "ssh.yaml"
    if vcs == "git":
        _build_checkout(tmp_path)
        url = f"git+ssh://git@example.org{tmp_path / 'server.git'}"
        options = "worktrees: [{dir: ../wt-%s, tag: v1}]"
    else:
        subprocess.run(["hg", "init", str(tmp_path / "hg")], check=True)
        (tmp_path / "hg" / "file").touch()
        commit = ["hg", "-R", str(tmp_path / "hg"), "commit", "--addremove"]
        subprocess.run([*commit, "--user", "a", "--message", "a"], check=True)
        url = f"hg+ssh://git@example.org/{tmp_path / 'hg'}"
        options = f"hg: {{ssh: '{ssh}'}}, working_copy: {{branch: default}}"
    entry = f"{{repo: '{url}', {options}}}"
    names = ["a", "b"] if vcs == "git" else ["a"]
    entries = [f"  {name}: {entry.replace('%s', name)}\n" for name in names]
    config.write_text(f"{tmp_path}/new/:\n{''.join(entries)}", encoding="utf-8")
    cli(["sync", "--all", "--file", str(config)])
    ssh.write_text(f"#!/bin/sh\necho '{error}' >&2\nexit 255\n", encoding="utf-8")
    return config


@pytest.mark.parametrize(
    "command",
    [
        "sync --all --jobs 1",
        "sync --all --jobs 2",
        "sync --all --dry-run --fetch",
        "worktree sync",
    ],
)
@pytest.mark.parametrize(
    ("error", "advice"),
    [
        (_LOCKED, "load it with ssh-add, then try again."),
        (_UNKNOWN, "SSH does not know the server yet"),
    ],
    ids=["locked", "unknown"],
)
def test_ssh_login_advice_is_given_once(
    command: str,
    error: str,
    advice: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Each repository failed with SSH's own words, and nothing said what to do."""
    config = _ssh_repos(tmp_path, monkeypatch, error)
    capsys.readouterr()

    with contextlib.suppress(SystemExit):
        cli([*command.split(), "--file", str(config)])
    printed = "".join(capsys.readouterr())
    assert printed.count(error) >= 2
    assert printed.count(advice) == 1

    with contextlib.suppress(SystemExit):
        cli([*command.split(), "--json", "--file", str(config)])
    assert advice not in "".join(capsys.readouterr())


@skip_if_hg_missing
def test_ssh_login_advice_for_mercurial(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The dry run asks a Mercurial server in another way than a Git server."""
    config = _ssh_repos(tmp_path, monkeypatch, _LOCKED, vcs="hg")
    capsys.readouterr()

    for options in ([], ["--dry-run", "--fetch"]):
        with contextlib.suppress(SystemExit):
            cli(["sync", "--all", *options, "--file", str(config)])
        assert "".join(capsys.readouterr()).count("ssh-add") == 1


def test_ssh_login_advice_for_worktrees_of_a_sync(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The checkout itself may need no server, and its new worktree does."""
    config = _ssh_repos(tmp_path, monkeypatch, _LOCKED)
    capsys.readouterr()

    def refuse(*args: object, **kwargs: object) -> WorktreeSyncResult:
        result = WorktreeSyncResult()
        result.add(
            WorktreePlanEntry(
                worktree_path=tmp_path / "wt",
                ref_type="tag",
                ref_value="v1",
                action=WorktreeAction.ERROR,
                error=_LOCKED,
            )
        )
        return result

    (tmp_path / "ssh").write_text(_WORKING_SSH, encoding="utf-8")
    monkeypatch.setattr(sys.modules["vcspull.cli.sync"], "sync_all_worktrees", refuse)
    for jobs in ("1", "2"):
        options = ["--include-worktrees", "--jobs", jobs, "--file", str(config)]
        with contextlib.suppress(SystemExit):
            cli(["sync", "--all", *options])
        assert "".join(capsys.readouterr()).count("ssh-add") == 1


@pytest.mark.parametrize(
    "error",
    [
        "cannot open '.git/FETCH_HEAD': Permission denied",
        "rsync: Permission denied (13)",
        f"WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!\n{_UNKNOWN}",
        f"you have requested strict checking.\n{_UNKNOWN}",
        f"Host key is marked as revoked.\n{_UNKNOWN}",
    ],
)
def test_ssh_login_advice_stays_out_of_other_failures(error: str) -> None:
    """Connecting once does not help here, and for a changed key it may do harm."""
    assert login_hint(error) is None


def test_advice_repeats_no_command_from_a_server(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A server writes part of an error, and names its default branch."""
    error = f"{_LOCKED} could not fetch --upload-pack=touch${{IFS}}x;id"
    config = _ssh_repos(tmp_path, monkeypatch, error)
    capsys.readouterr()

    with contextlib.suppress(SystemExit):
        cli(["sync", "--all", "--file", str(config)])
    advice = [
        line for line in capsys.readouterr().err.splitlines() if line.startswith("→")
    ]
    assert any("ssh-add" in line for line in advice)
    for line in advice:
        assert "touch" not in line.replace(
            "'remote.--upload-pack=touch${IFS}x;id.skipFetchAll'", ""
        )

    repo: ConfigDict = {
        "vcs": "git",
        "name": "a",
        "path": tmp_path / "new" / "a",
        "url": "",
        "workspace_root": f"{tmp_path}/new/",
        "working_copy": {"branch": "x;id"},
    }
    hint = _failure_hint(repo, "fast-forward required")
    assert hint is not None
    assert hint.endswith(" rebase 'origin/x;id' 'x;id'")


@pytest.mark.skipif(os.name != "posix", reason="POSIX sessions")
def test_stopped_dry_run_needs_no_ps(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git and SSH went on after Ctrl-C where the ``ps`` program is missing."""
    started = tmp_path / "started"
    threads = [
        threading.Thread(
            target=_ask_server,
            args=(["sh", "-c", f"sleep 60 & echo $! > {started}; wait"], tmp_path),
            kwargs={"config": SyncPlanConfig(fetch=True, offline=False, timeout=60)},
        )
    ]
    threads[0].start()
    while not (started.exists() and started.read_text(encoding="utf-8").strip()):
        time.sleep(0.01)
    child = int(started.read_text(encoding="utf-8"))
    monkeypatch.setenv("PATH", str(tmp_path))

    _stop_checks(threads)

    assert not threads[0].is_alive()
    deadline = time.monotonic() + 5
    while _runs(child) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not _runs(child)


def _runs(pid: int) -> bool:
    """Return whether the process *pid* exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True
