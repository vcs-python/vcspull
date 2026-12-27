"""Tests for sync planner helper utilities."""

from __future__ import annotations

import collections.abc as cabc
import json
import os
import shutil
import subprocess
import typing as t

import pytest
from libvcs.pytest_plugin import (
    hg_remote_repo_single_commit_post_init,
    skip_if_hg_missing,
)

from vcspull.cli import cli
from vcspull.cli._output import PlanAction
from vcspull.cli.sync import SyncPlanConfig, _build_plan_entry, _maybe_fetch, sync

if t.TYPE_CHECKING:
    import pathlib

    from libvcs.pytest_plugin import CreateRepoFn
    from libvcs.sync.git import GitSync


CompletedProcessArgs: t.TypeAlias = (
    str
    | bytes
    | os.PathLike[str]
    | os.PathLike[bytes]
    | cabc.Sequence[str | bytes | os.PathLike[str] | os.PathLike[bytes]]
)


class MaybeFetchFixture(t.NamedTuple):
    """Fixture for _maybe_fetch behaviours."""

    test_id: str
    fetch: bool
    offline: bool
    create_repo: bool
    create_git_dir: bool
    subprocess_behavior: str | None
    expected_result: tuple[bool, str | None]


MAYBE_FETCH_FIXTURES: list[MaybeFetchFixture] = [
    MaybeFetchFixture(
        test_id="offline-short-circuit",
        fetch=True,
        offline=True,
        create_repo=True,
        create_git_dir=True,
        subprocess_behavior=None,
        expected_result=(True, None),
    ),
    MaybeFetchFixture(
        test_id="no-git-directory",
        fetch=True,
        offline=False,
        create_repo=True,
        create_git_dir=False,
        subprocess_behavior=None,
        expected_result=(True, None),
    ),
    MaybeFetchFixture(
        test_id="missing-git-executable",
        fetch=True,
        offline=False,
        create_repo=True,
        create_git_dir=True,
        subprocess_behavior="file-not-found",
        expected_result=(False, "git executable not found"),
    ),
    MaybeFetchFixture(
        test_id="fetch-non-zero-exit",
        fetch=True,
        offline=False,
        create_repo=True,
        create_git_dir=True,
        subprocess_behavior="non-zero",
        expected_result=(False, "remote rejected"),
    ),
    MaybeFetchFixture(
        test_id="fetch-oserror",
        fetch=True,
        offline=False,
        create_repo=True,
        create_git_dir=True,
        subprocess_behavior="os-error",
        expected_result=(False, "Permission denied"),
    ),
    MaybeFetchFixture(
        test_id="fetch-disabled",
        fetch=False,
        offline=False,
        create_repo=True,
        create_git_dir=True,
        subprocess_behavior="non-zero",
        expected_result=(True, None),
    ),
    MaybeFetchFixture(
        test_id="fetch-timeout",
        fetch=True,
        offline=False,
        create_repo=True,
        create_git_dir=True,
        subprocess_behavior="timeout",
        expected_result=(False, None),  # message checked separately via startswith
    ),
]


@pytest.mark.parametrize(
    list(MaybeFetchFixture._fields),
    MAYBE_FETCH_FIXTURES,
    ids=[fixture.test_id for fixture in MAYBE_FETCH_FIXTURES],
)
def test_maybe_fetch_behaviour(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    test_id: str,
    fetch: bool,
    offline: bool,
    create_repo: bool,
    create_git_dir: bool,
    subprocess_behavior: str | None,
    expected_result: tuple[bool, str | None],
) -> None:
    """Ensure _maybe_fetch handles subprocess outcomes correctly."""
    repo_path = tmp_path / "repo"
    if create_repo:
        repo_path.mkdir()
    if create_git_dir:
        (repo_path / ".git").mkdir(parents=True, exist_ok=True)

    if subprocess_behavior:

        def _patched_run(
            args: CompletedProcessArgs,
            **kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            if subprocess_behavior == "file-not-found":
                error_message = "git executable not found"
                raise FileNotFoundError(error_message)
            if subprocess_behavior == "os-error":
                error_message = "Permission denied"
                raise OSError(error_message)
            if subprocess_behavior == "timeout":
                raise subprocess.TimeoutExpired(cmd=args, timeout=120)
            if subprocess_behavior == "non-zero":
                return subprocess.CompletedProcess(
                    args=args,
                    returncode=1,
                    stdout="",
                    stderr="remote rejected",
                )
            return subprocess.CompletedProcess(
                args=args,
                returncode=0,
                stdout="",
                stderr="",
            )

        monkeypatch.setattr("subprocess.run", _patched_run)

    result = _maybe_fetch(
        repo_path=repo_path,
        config=SyncPlanConfig(fetch=fetch, offline=offline),
    )

    ok, message = result
    assert ok == expected_result[0]
    if subprocess_behavior == "timeout":
        assert message is not None
        assert "timed out" in message
    else:
        assert result == expected_result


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
    if state == "worktree inside":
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
    elif state != "dirty behind" or test_id == "dirty-preserve":
        assert head() != before
    output = capsys.readouterr().out
    assert ("no branch or tag holds" in output) is ("no branch or tag" in detail)
    assert ("behind by 1 (drift: warn)" in output) is (test_id == "warn")


@pytest.mark.parametrize(
    ("state", "hint"),
    [
        ("dirty", "Commit or stash them, or set 'dirty: preserve' to carry them over"),
        ("ahead behind", "git -C CHECKOUT rebase origin/main"),
        ("folder with files", "CHECKOUT is not a checkout. Move it away"),
        ("on another branch", "This branch has no matching remote branch."),
        ("worktree inside", "CHECKOUT/trees/fix is a checkout inside this one"),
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

    output = capsys.readouterr().out
    assert "✗ Failed syncing flask" in output
    assert hint.replace("CHECKOUT", str(checkout)) in output


def test_failed_sync_of_a_shallow_clone_says_how_to_deepen_it(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With ``git.depth``, an older tag exists on the server and not here."""
    _other, checkout, config = _build_checkout(tmp_path)
    shutil.rmtree(checkout)
    with config.open("a", encoding="utf-8") as file:
        file.write("    git: {depth: 1}\n    working_copy: {rev: v1}\n")

    cli(["sync", "--all", "--file", str(config)])

    output = capsys.readouterr().out
    assert "Revision v1 could not be checked out" in output
    assert f"git -C {checkout} fetch --unshallow --tags" in output
    assert "Select a branch" not in output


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
        (["--all", "--offline"], 2, "--offline needs --dry-run"),
        (["nope", "--dry-run", "--exit-on-error"], 1, "No repo found in config(s) for"),
    ],
    ids=["offline-sync", "unmatched-preview"],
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


def test_maybe_fetch_passes_no_prompt_env(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify _maybe_fetch sets GIT_TERMINAL_PROMPT=0 to prevent hangs."""
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    (repo_path / ".git").mkdir()

    captured_kwargs: dict[str, t.Any] = {}

    def _spy_run(
        *args: t.Any,
        **kwargs: t.Any,
    ) -> subprocess.CompletedProcess[str]:
        captured_kwargs.update(kwargs)
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout="",
            stderr="",
        )

    monkeypatch.setattr("subprocess.run", _spy_run)

    _maybe_fetch(
        repo_path=repo_path,
        config=SyncPlanConfig(fetch=True, offline=False),
    )

    assert "env" in captured_kwargs, "subprocess.run must receive env kwarg"
    assert captured_kwargs["env"].get("GIT_TERMINAL_PROMPT") == "0"


def test_maybe_fetch_passes_timeout(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify _maybe_fetch sets a timeout to prevent indefinite blocking."""
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    (repo_path / ".git").mkdir()

    captured_kwargs: dict[str, t.Any] = {}

    def _spy_run(
        *args: t.Any,
        **kwargs: t.Any,
    ) -> subprocess.CompletedProcess[str]:
        captured_kwargs.update(kwargs)
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout="",
            stderr="",
        )

    monkeypatch.setattr("subprocess.run", _spy_run)

    _maybe_fetch(
        repo_path=repo_path,
        config=SyncPlanConfig(fetch=True, offline=False),
    )

    assert "timeout" in captured_kwargs, "subprocess.run must receive timeout kwarg"
    assert captured_kwargs["timeout"] > 0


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
