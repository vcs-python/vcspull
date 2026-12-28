"""Test CLI entry point for for vcspull."""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import sys
import typing as t

import pytest
import yaml
from libvcs.pytest_plugin import (
    git_remote_repo_single_commit_post_init,
    hg_remote_repo_single_commit_post_init,
    skip_if_hg_missing,
    skip_if_svn_missing,
    svn_remote_repo_single_commit_post_init,
)
from libvcs.sync.base import SyncResult
from libvcs.sync.git import GitSync

from vcspull.__about__ import __version__
from vcspull._internal.private_path import PrivatePath
from vcspull.cli import cli
from vcspull.cli._output import (
    JsonValue,
    PlanAction,
    PlanEntry,
    PlanResult,
    PlanSummary,
)
from vcspull.cli._workspaces import NO_REPOS_FOR_TERM_MSG
from vcspull.cli.sync import EXIT_ON_ERROR_MSG

from .helpers import write_config

sync_module = importlib.import_module("vcspull.cli.sync")

RepoConfig: t.TypeAlias = dict[str, str | dict[str, str]]
ConfigData: t.TypeAlias = dict[str, dict[str, RepoConfig]]
OperationSubset: t.TypeAlias = dict[str, JsonValue]
RepoRecord: t.TypeAlias = dict[str, str]

if t.TYPE_CHECKING:
    from typing import TypeAlias

    from libvcs.pytest_plugin import CreateRepoFn

    ExpectedOutput: TypeAlias = str | list[str] | None


class SyncCLINonExistentRepo(t.NamedTuple):
    """Pytest fixture for vcspull syncing when repo does not exist."""

    # pytest internal: used for naming test
    test_id: str

    # test parameters
    sync_args: list[str]
    expected_exit_code: int
    expected_in_out: ExpectedOutput = None
    expected_not_in_out: ExpectedOutput = None
    expected_in_err: ExpectedOutput = None
    expected_not_in_err: ExpectedOutput = None


SYNC_CLI_EXISTENT_REPO_FIXTURES: list[SyncCLINonExistentRepo] = [
    SyncCLINonExistentRepo(
        test_id="exists",
        sync_args=["my_git_project"],
        expected_exit_code=0,
        expected_in_out="Synced my_git_project",
        expected_not_in_out=NO_REPOS_FOR_TERM_MSG.format(name="my_git_repo"),
    ),
    SyncCLINonExistentRepo(
        test_id="non-existent-only",
        sync_args=["this_isnt_in_the_config"],
        expected_exit_code=0,
        expected_in_out=NO_REPOS_FOR_TERM_MSG.format(name="this_isnt_in_the_config"),
    ),
    SyncCLINonExistentRepo(
        test_id="non-existent-mixed",
        sync_args=["this_isnt_in_the_config", "my_git_project", "another"],
        expected_exit_code=0,
        expected_in_out=[
            NO_REPOS_FOR_TERM_MSG.format(name="this_isnt_in_the_config"),
            NO_REPOS_FOR_TERM_MSG.format(name="another"),
        ],
        expected_not_in_out=NO_REPOS_FOR_TERM_MSG.format(name="my_git_repo"),
    ),
]


@pytest.mark.parametrize(
    list(SyncCLINonExistentRepo._fields),
    SYNC_CLI_EXISTENT_REPO_FIXTURES,
    ids=[test.test_id for test in SYNC_CLI_EXISTENT_REPO_FIXTURES],
)
def test_sync_cli_filter_non_existent(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
    test_id: str,
    sync_args: list[str],
    expected_exit_code: int,
    expected_in_out: ExpectedOutput,
    expected_not_in_out: ExpectedOutput,
    expected_in_err: ExpectedOutput,
    expected_not_in_err: ExpectedOutput,
) -> None:
    """Tests vcspull syncing when repo does not exist."""
    config = {
        "~/github_projects/": {
            "my_git_project": {
                "url": f"git+file://{git_repo.path}",
                "remotes": {"test_remote": f"git+file://{git_repo.path}"},
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)

    with contextlib.suppress(SystemExit):
        cli(["sync", *sync_args])

    captured = capsys.readouterr()
    output = "".join([*caplog.messages, captured.out, captured.err])

    if expected_in_out is not None:
        if isinstance(expected_in_out, str):
            expected_in_out = [expected_in_out]
        for needle in expected_in_out:
            assert needle in output

    if expected_not_in_out is not None:
        if isinstance(expected_not_in_out, str):
            expected_not_in_out = [expected_not_in_out]
        for needle in expected_not_in_out:
            assert needle not in output


def test_sync_none_message_for_path_pattern(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
) -> None:
    """Path-like patterns that match no repo should show the search term, not 'None'.

    When a user runs ``vcspull sync ~/nonexistent_path/``, the CLI classifies the
    argument as a *path* (not a name).  The ``name`` variable stays ``None``, but
    the error message formats with ``name``, producing::

        No repo found in config(s) for "None"

    instead of::

        No repo found in config(s) for "~/nonexistent_path/"
    """
    config = {
        "~/github_projects/": {
            "my_git_project": {
                "url": f"git+file://{git_repo.path}",
                "remotes": {"test_remote": f"git+file://{git_repo.path}"},
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.INFO)

    with contextlib.suppress(SystemExit):
        cli(["sync", "~/nonexistent_path/"])

    captured = capsys.readouterr()
    output = "".join([*caplog.messages, captured.out, captured.err])

    # The actual search term should appear in the message
    assert "~/nonexistent_path/" in output
    # The Python None literal should NOT appear
    assert '"None"' not in output


class CLIFixture(t.NamedTuple):
    """Pytest fixture for vcspull CLI subcommands."""

    # pytest internal: used for naming test
    test_id: str

    # test params
    cli_args: list[str]
    expected_exit_code: int
    expected_in_out: ExpectedOutput = None
    expected_not_in_out: ExpectedOutput = None
    expected_in_err: ExpectedOutput = None
    expected_not_in_err: ExpectedOutput = None


CLI_FIXTURES: list[CLIFixture] = [
    # Empty (root command)
    CLIFixture(
        test_id="empty",
        cli_args=[],
        expected_exit_code=0,
        expected_in_out=["{sync", "positional arguments:"],
    ),
    # Version
    CLIFixture(
        test_id="--version",
        cli_args=["--version"],
        expected_exit_code=0,
        expected_in_out=[__version__, ", libvcs"],
    ),
    CLIFixture(
        test_id="-V",
        cli_args=["-V"],
        expected_exit_code=0,
        expected_in_out=[__version__, ", libvcs"],
    ),
    # Help
    CLIFixture(
        test_id="--help",
        cli_args=["--help"],
        expected_exit_code=0,
        expected_in_out=["{sync", "positional arguments:"],
    ),
    CLIFixture(
        test_id="-h",
        cli_args=["-h"],
        expected_exit_code=0,
        expected_in_out=["{sync", "positional arguments:"],
    ),
    # Sync: No args shows help
    CLIFixture(
        test_id="sync--empty",
        cli_args=["sync"],
        expected_exit_code=0,
        expected_in_out=["--all", "--dry-run", "Synchronize VCS repositories"],
    ),
    # Sync: --all syncs all repos
    CLIFixture(
        test_id="sync--all",
        cli_args=["sync", "--all"],
        expected_exit_code=0,
        expected_in_out="my_git_repo",
    ),
    # Sync: --all with patterns is an error
    CLIFixture(
        test_id="sync--all-with-patterns",
        cli_args=["sync", "--all", "my_git_repo"],
        expected_exit_code=2,
        expected_in_err="--all cannot be combined with positional patterns",
    ),
    # Sync: Help
    CLIFixture(
        test_id="sync---help",
        cli_args=["sync", "--help"],
        expected_exit_code=0,
        expected_in_out=["filter", "--exit-on-error"],
        expected_not_in_out="--version",
    ),
    CLIFixture(
        test_id="sync--h",
        cli_args=["sync", "-h"],
        expected_exit_code=0,
        expected_in_out=["filter", "--exit-on-error"],
        expected_not_in_out="--version",
    ),
    # Sync: Repo terms
    CLIFixture(
        test_id="sync--one-repo-term",
        cli_args=["sync", "my_git_repo"],
        expected_exit_code=0,
        expected_in_out="my_git_repo",
    ),
    # Search: No args shows help
    CLIFixture(
        test_id="search--empty",
        cli_args=["search"],
        expected_exit_code=0,
        expected_in_out=["search query terms", "--ignore-case"],
    ),
    # Add: No args shows help
    CLIFixture(
        test_id="add--empty",
        cli_args=["add"],
        expected_exit_code=0,
        expected_in_out=["Filesystem path", "--workspace"],
    ),
    # Discover: No args shows help
    CLIFixture(
        test_id="discover--empty",
        cli_args=["discover"],
        expected_exit_code=0,
        expected_in_out=["Directory to scan", "--recursive"],
    ),
    # Sync: -a short flag (alias for --all)
    CLIFixture(
        test_id="sync--a-short-flag",
        cli_args=["sync", "-a"],
        expected_exit_code=0,
        expected_in_out="my_git_repo",
    ),
    # Sync: "*" pattern (equivalent to --all)
    CLIFixture(
        test_id="sync--star-pattern",
        cli_args=["sync", "*"],
        expected_exit_code=0,
        expected_in_out="my_git_repo",
    ),
    # Sync: --all --dry-run produces a plan
    CLIFixture(
        test_id="sync--all--dry-run",
        cli_args=["sync", "--all", "--dry-run"],
        expected_exit_code=0,
        expected_in_out="Plan:",
    ),
]


class CLINegativeFixture(t.NamedTuple):
    """Fixture for CLI negative flow validation."""

    test_id: str
    cli_args: list[str]
    scenario: t.Literal["discover-non-dict-config", "status-missing-git"]
    expected_stderr_fragment: str | None
    expected_stdout_fragment: str | None


CLI_NEGATIVE_FIXTURES: list[CLINegativeFixture] = [
    CLINegativeFixture(
        test_id="discover-invalid-config",
        cli_args=["discover"],
        scenario="discover-non-dict-config",
        expected_stderr_fragment="config.yaml: expected workspace roots such as",
        expected_stdout_fragment=None,
    ),
    CLINegativeFixture(
        test_id="status-missing-git",
        cli_args=["status", "--detailed"],
        scenario="status-missing-git",
        expected_stderr_fragment=None,
        expected_stdout_fragment="Summary:",
    ),
]


@pytest.mark.parametrize(
    list(CLIFixture._fields),
    CLI_FIXTURES,
    ids=[test.test_id for test in CLI_FIXTURES],
)
def test_cli_subcommands(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
    test_id: str,
    cli_args: list[str],
    expected_exit_code: int,
    expected_in_out: ExpectedOutput,
    expected_not_in_out: ExpectedOutput,
    expected_in_err: ExpectedOutput,
    expected_not_in_err: ExpectedOutput,
) -> None:
    """Tests for vcspull CLI subcommands."""
    config = {
        "~/github_projects/": {
            "my_git_repo": {
                "url": f"git+file://{git_repo.path}",
                "remotes": {"test_remote": f"git+file://{git_repo.path}"},
            },
            "broken_repo": {
                "url": f"git+file://{git_repo.path}",
                "remotes": {"test_remote": "git+file://non-existent-remote"},
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    # Build resolved args, injecting -f for commands that need explicit config
    resolved_args = list(cli_args)
    if (
        resolved_args
        and resolved_args[0] == "sync"
        and "--help" not in resolved_args
        and "-h" not in resolved_args
    ):
        # Inject config file path for sync commands to ensure test isolation
        resolved_args.extend(["-f", str(yaml_config)])

    # CLI can sync
    exit_code = 0
    try:
        cli(resolved_args)
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else 0

    assert exit_code == expected_exit_code

    result = capsys.readouterr()
    out = result.out
    err = result.err

    if expected_in_out is not None:
        if isinstance(expected_in_out, str):
            expected_in_out = [expected_in_out]
        for needle in expected_in_out:
            assert needle in out

    if expected_not_in_out is not None:
        if isinstance(expected_not_in_out, str):
            expected_not_in_out = [expected_not_in_out]
        for needle in expected_not_in_out:
            assert needle not in out

    if expected_in_err is not None:
        if isinstance(expected_in_err, str):
            expected_in_err = [expected_in_err]
        for needle in expected_in_err:
            assert needle in err

    if expected_not_in_err is not None:
        if isinstance(expected_not_in_err, str):
            expected_not_in_err = [expected_not_in_err]
        for needle in expected_not_in_err:
            assert needle not in err


def test_sync_no_patterns_no_parser_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Calling sync() programmatically with no patterns/--all/parser should warn."""
    from vcspull.cli.sync import sync

    with caplog.at_level(logging.WARNING, logger="vcspull.cli.sync"):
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
            parser=None,
        )

    assert any("nothing to do" in record.message for record in caplog.records)


class SyncBrokenFixture(t.NamedTuple):
    """Tests for vcspull  sync when something breaks."""

    # pytest internal: used for naming test
    test_id: str

    # test params
    sync_args: list[str]
    expected_exit_code: int
    expected_in_out: ExpectedOutput = None
    expected_not_in_out: ExpectedOutput = None
    expected_in_err: ExpectedOutput = None
    expected_not_in_err: ExpectedOutput = None


SYNC_BROKEN_REPO_FIXTURES: list[SyncBrokenFixture] = [
    SyncBrokenFixture(
        test_id="normal-checkout",
        sync_args=["my_git_repo"],
        expected_exit_code=0,
        expected_in_out="Synced my_git_repo",
    ),
    SyncBrokenFixture(
        test_id="normal-checkout--exit-on-error",
        sync_args=["my_git_repo", "--exit-on-error"],
        expected_exit_code=0,
        expected_in_out="Synced my_git_repo",
    ),
    SyncBrokenFixture(
        test_id="normal-checkout--x",
        sync_args=["my_git_repo", "-x"],
        expected_exit_code=0,
        expected_in_out="Synced my_git_repo",
    ),
    SyncBrokenFixture(
        test_id="normal-first-broken",
        sync_args=["my_git_repo_not_found", "my_git_repo"],
        expected_exit_code=0,
        expected_not_in_out=EXIT_ON_ERROR_MSG,
    ),
    SyncBrokenFixture(
        test_id="normal-last-broken",
        sync_args=["my_git_repo", "my_git_repo_not_found"],
        expected_exit_code=0,
        expected_not_in_out=EXIT_ON_ERROR_MSG,
    ),
    SyncBrokenFixture(
        test_id="exit-on-error--exit-on-error-first-broken",
        sync_args=["my_git_repo_not_found", "my_git_repo", "--exit-on-error"],
        expected_exit_code=1,
        expected_in_err=EXIT_ON_ERROR_MSG,
    ),
    SyncBrokenFixture(
        test_id="exit-on-error--x-first-broken",
        sync_args=["my_git_repo_not_found", "my_git_repo", "-x"],
        expected_exit_code=1,
        expected_in_err=EXIT_ON_ERROR_MSG,
        expected_not_in_out="master",
    ),
    #
    # Verify ordering
    #
    SyncBrokenFixture(
        test_id="exit-on-error--exit-on-error-last-broken",
        sync_args=["my_git_repo", "my_git_repo_not_found", "-x"],
        expected_exit_code=1,
        expected_in_out="Synced my_git_repo",
        expected_in_err=EXIT_ON_ERROR_MSG,
    ),
    SyncBrokenFixture(
        test_id="exit-on-error--x-last-item",
        sync_args=["my_git_repo", "my_git_repo_not_found", "--exit-on-error"],
        expected_exit_code=1,
        expected_in_out="Synced my_git_repo",
        expected_in_err=EXIT_ON_ERROR_MSG,
    ),
]


@pytest.mark.parametrize(
    list(SyncBrokenFixture._fields),
    SYNC_BROKEN_REPO_FIXTURES,
    ids=[test.test_id for test in SYNC_BROKEN_REPO_FIXTURES],
)
def test_sync_broken(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
    test_id: str,
    sync_args: list[str],
    expected_exit_code: int,
    expected_in_out: ExpectedOutput,
    expected_not_in_out: ExpectedOutput,
    expected_in_err: ExpectedOutput,
    expected_not_in_err: ExpectedOutput,
) -> None:
    """Tests for syncing in vcspull when unexpected error occurs."""
    github_projects = user_path / "github_projects"
    my_git_repo = github_projects / "my_git_repo"
    if my_git_repo.is_dir():
        shutil.rmtree(my_git_repo)

    config = {
        "~/github_projects/": {
            "my_git_repo": {
                "url": f"git+file://{git_repo.path}",
                "remotes": {"test_remote": f"git+file://{git_repo.path}"},
            },
            "my_git_repo_not_found": {
                "url": "git+file:///dev/null",
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    # CLI can sync
    assert isinstance(sync_args, list)

    with contextlib.suppress(SystemExit):
        cli(["sync", *sync_args])

    result = capsys.readouterr()
    out = "".join(list(result.out))
    err = "".join(list(result.err))

    if expected_in_out is not None:
        if isinstance(expected_in_out, str):
            expected_in_out = [expected_in_out]
        for needle in expected_in_out:
            assert needle in out

    if expected_not_in_out is not None:
        if isinstance(expected_not_in_out, str):
            expected_not_in_out = [expected_not_in_out]
        for needle in expected_not_in_out:
            assert needle not in out

    if expected_in_err is not None:
        if isinstance(expected_in_err, str):
            expected_in_err = [expected_in_err]
        for needle in expected_in_err:
            assert needle in err

    if expected_not_in_err is not None:
        if isinstance(expected_not_in_err, str):
            expected_not_in_err = [expected_not_in_err]
        for needle in expected_not_in_err:
            assert needle not in err


class SyncErroredRepoFixture(t.NamedTuple):
    """Tests for vcspull sync when a git operation fails silently in libvcs."""

    test_id: str
    sync_args: list[str]
    expected_in_out: ExpectedOutput = None
    expected_not_in_out: ExpectedOutput = None
    expected_in_err: ExpectedOutput = None
    expected_not_in_err: ExpectedOutput = None


SYNC_ERRORED_REPO_FIXTURES: list[SyncErroredRepoFixture] = [
    SyncErroredRepoFixture(
        test_id="fetch-failure-shows-failed",
        sync_args=["my_errored_repo"],
        expected_in_out="Failed syncing",
        expected_not_in_out="Synced my_errored_repo",
    ),
    SyncErroredRepoFixture(
        test_id="fetch-failure-exit-on-error",
        sync_args=["my_errored_repo", "--exit-on-error"],
        expected_in_out=["1 failed", "Full debug log:"],
        expected_in_err=f"{EXIT_ON_ERROR_MSG}\n",
    ),
    SyncErroredRepoFixture(
        test_id="mixed-good-and-fetch-failure",
        sync_args=["my_good_repo", "my_errored_repo"],
        expected_in_out=["Synced my_good_repo", "Failed syncing my_errored_repo"],
    ),
    SyncErroredRepoFixture(
        test_id="fetch-failure-summary-line",
        sync_args=["my_errored_repo"],
        expected_in_out=[
            "Failed syncing",
            "Summary:",
            "1 repos",
            "0 synced",
            "1 failed",
        ],
    ),
    SyncErroredRepoFixture(
        test_id="mixed-good-and-fetch-failure-summary-line",
        sync_args=["my_good_repo", "my_errored_repo"],
        expected_in_out=[
            "Synced my_good_repo",
            "Failed syncing my_errored_repo",
            "Summary:",
            "2 repos",
            "1 synced",
            "1 failed",
        ],
    ),
]


@pytest.mark.parametrize(
    list(SyncErroredRepoFixture._fields),
    SYNC_ERRORED_REPO_FIXTURES,
    ids=[test.test_id for test in SYNC_ERRORED_REPO_FIXTURES],
)
def test_sync_errored_repo(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
    test_id: str,
    sync_args: list[str],
    expected_in_out: ExpectedOutput,
    expected_not_in_out: ExpectedOutput,
    expected_in_err: ExpectedOutput,
    expected_not_in_err: ExpectedOutput,
) -> None:
    """Tests for syncing in vcspull when git operations fail (e.g. fetch error).

    Unlike test_sync_broken which tests repos that can't be cloned at all,
    this tests repos that clone successfully but then fail on subsequent sync
    due to the remote becoming unreachable. Before SyncResult, these failures
    were silently swallowed and reported as successful syncs.
    """
    github_projects = user_path / "github_projects"

    from libvcs._internal.run import run as libvcs_run

    # git_repo comes from libvcs pytest plugin — already has a valid remote
    good_remote_url = f"git+file://{git_repo.path}"

    # Create a bare remote for the errored repo, with an initial commit
    # so that the clone + update_repo cycle succeeds on first sync.
    errored_remote_dir = tmp_path / "errored_remote"
    errored_remote_dir.mkdir()
    libvcs_run(["git", "init", "--bare"], cwd=errored_remote_dir)

    # Bootstrap the bare remote with a commit via a temporary clone
    bootstrap_dir = tmp_path / "bootstrap"
    libvcs_run(
        ["git", "clone", str(errored_remote_dir), str(bootstrap_dir)],
    )
    (bootstrap_dir / "initial.txt").write_text("init", encoding="utf-8")
    libvcs_run(["git", "add", "initial.txt"], cwd=bootstrap_dir)
    libvcs_run(["git", "commit", "-m", "initial commit"], cwd=bootstrap_dir)
    libvcs_run(["git", "push", "origin", "master"], cwd=bootstrap_dir)

    # Add a second commit and push so we can create a "behind" state
    (bootstrap_dir / "second.txt").write_text("second", encoding="utf-8")
    libvcs_run(["git", "add", "second.txt"], cwd=bootstrap_dir)
    libvcs_run(["git", "commit", "-m", "second commit"], cwd=bootstrap_dir)
    libvcs_run(["git", "push", "origin", "master"], cwd=bootstrap_dir)
    shutil.rmtree(bootstrap_dir)

    errored_remote_url = f"git+file://{errored_remote_dir}"

    config: dict[str, dict[str, dict[str, t.Any]]] = {
        "~/github_projects/": {
            "my_good_repo": {
                "url": good_remote_url,
                "remotes": {"origin": good_remote_url},
            },
            "my_errored_repo": {
                "url": errored_remote_url,
                "remotes": {"origin": errored_remote_url},
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)

    # First sync: clone both repos successfully
    for repo_name in ("my_good_repo", "my_errored_repo"):
        repo_dir = github_projects / repo_name
        if repo_dir.exists():
            shutil.rmtree(repo_dir)
    with contextlib.suppress(SystemExit):
        cli(["sync", "my_good_repo", "my_errored_repo"])
    capsys.readouterr()  # Discard initial sync output

    # Reset the errored repo's local clone back one commit to create
    # a "behind" state that will trigger a fetch on the next sync.
    errored_repo_dir = github_projects / "my_errored_repo"
    libvcs_run(["git", "reset", "--hard", "HEAD^"], cwd=errored_repo_dir)

    # Delete the errored remote to cause fetch failure on next sync
    shutil.rmtree(errored_remote_dir)

    # Second sync: should show failure for errored repo
    with contextlib.suppress(SystemExit):
        cli(["sync", *sync_args])

    result = capsys.readouterr()
    out = result.out + result.err
    err = "".join(list(result.err))

    if expected_in_out is not None:
        if isinstance(expected_in_out, str):
            expected_in_out = [expected_in_out]
        for needle in expected_in_out:
            assert needle in out, f"Expected {needle!r} in stdout: {out!r}"

    if expected_not_in_out is not None:
        if isinstance(expected_not_in_out, str):
            expected_not_in_out = [expected_not_in_out]
        for needle in expected_not_in_out:
            assert needle not in out, f"Did not expect {needle!r} in stdout: {out!r}"

    if expected_in_err is not None:
        if isinstance(expected_in_err, str):
            expected_in_err = [expected_in_err]
        for needle in expected_in_err:
            assert needle in err, f"Expected {needle!r} in stderr: {err!r}"

    if expected_not_in_err is not None:
        if isinstance(expected_not_in_err, str):
            expected_not_in_err = [expected_not_in_err]
        for needle in expected_not_in_err:
            assert needle not in err, f"Did not expect {needle!r} in stderr: {err!r}"


class SyncRevBranchMismatchFixture(t.NamedTuple):
    """Tests for vcspull sync when git rev references a non-existent branch."""

    test_id: str
    sync_args: list[str]
    expected_in_out: ExpectedOutput = None
    expected_not_in_out: ExpectedOutput = None
    expected_in_err: ExpectedOutput = None
    expected_not_in_err: ExpectedOutput = None


SYNC_REV_BRANCH_MISMATCH_FIXTURES: list[SyncRevBranchMismatchFixture] = [
    SyncRevBranchMismatchFixture(
        test_id="rev-master-on-main-only-remote",
        sync_args=["my_repo"],
        expected_in_out=[
            "Failed syncing",
            "could not be checked out",
            "working_copy.branch",
            "Available remote branches: origin/main",
        ],
        expected_not_in_out="Synced my_repo",
    ),
    SyncRevBranchMismatchFixture(
        test_id="rev-master-on-main-only-remote--exit-on-error",
        sync_args=["my_repo", "--exit-on-error"],
        expected_in_err=EXIT_ON_ERROR_MSG,
    ),
]


@pytest.mark.parametrize(
    list(SyncRevBranchMismatchFixture._fields),
    SYNC_REV_BRANCH_MISMATCH_FIXTURES,
    ids=[test.test_id for test in SYNC_REV_BRANCH_MISMATCH_FIXTURES],
)
def test_sync_rev_branch_mismatch(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    test_id: str,
    sync_args: list[str],
    expected_in_out: ExpectedOutput,
    expected_not_in_out: ExpectedOutput,
    expected_in_err: ExpectedOutput,
    expected_not_in_err: ExpectedOutput,
) -> None:
    """Tests for syncing when git rev references a branch that doesn't exist.

    Creates a bare remote with only a 'main' branch, then configures vcspull
    with rev: master. The checkout of 'master' fails because the branch
    doesn't exist on the remote, exercising the checkout error path in
    GitSync.update_repo().
    """
    from libvcs._internal.run import run as libvcs_run

    # Create a bare remote with only a 'main' branch (no 'master')
    remote_dir = tmp_path / "main_only_remote"
    remote_dir.mkdir()
    libvcs_run(["git", "init", "--bare", "--initial-branch=main"], cwd=remote_dir)

    # Bootstrap the bare remote with a commit via a temporary clone
    bootstrap_dir = tmp_path / "bootstrap"
    libvcs_run(["git", "clone", str(remote_dir), str(bootstrap_dir)])
    (bootstrap_dir / "initial.txt").write_text("init", encoding="utf-8")
    libvcs_run(["git", "add", "initial.txt"], cwd=bootstrap_dir)
    libvcs_run(["git", "commit", "-m", "initial commit"], cwd=bootstrap_dir)
    libvcs_run(["git", "push", "origin", "main"], cwd=bootstrap_dir)
    shutil.rmtree(bootstrap_dir)

    github_projects = user_path / "github_projects"
    config: dict[str, dict[str, dict[str, t.Any]]] = {
        "~/github_projects/": {
            "my_repo": {
                "url": f"git+file://{remote_dir}",
                "remotes": {"origin": f"git+file://{remote_dir}"},
                "rev": "master",
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)

    # Clean up any prior clone
    repo_dir = github_projects / "my_repo"
    if repo_dir.exists():
        shutil.rmtree(repo_dir)

    # Single sync: clone gets 'main', then update_repo() tries
    # git checkout master → fails (no such branch)
    with contextlib.suppress(SystemExit):
        cli(["sync", *sync_args])

    result = capsys.readouterr()
    out = result.out + result.err
    err = "".join(list(result.err))

    if expected_in_out is not None:
        if isinstance(expected_in_out, str):
            expected_in_out = [expected_in_out]
        for needle in expected_in_out:
            assert needle in out, f"Expected {needle!r} in stdout: {out!r}"

    if expected_not_in_out is not None:
        if isinstance(expected_not_in_out, str):
            expected_not_in_out = [expected_not_in_out]
        for needle in expected_not_in_out:
            assert needle not in out, f"Did not expect {needle!r} in stdout: {out!r}"

    if expected_in_err is not None:
        if isinstance(expected_in_err, str):
            expected_in_err = [expected_in_err]
        for needle in expected_in_err:
            assert needle in err, f"Expected {needle!r} in stderr: {err!r}"

    if expected_not_in_err is not None:
        if isinstance(expected_not_in_err, str):
            expected_not_in_err = [expected_not_in_err]
        for needle in expected_not_in_err:
            assert needle not in err, f"Did not expect {needle!r} in stderr: {err!r}"


def test_sync_ambiguous_branch_dir_name(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
) -> None:
    """Regression test: branch name matching a directory must not cause fatal.

    When a git repo has both a local branch ``notes`` (not a remote-tracking
    ref) and a directory ``notes/``, bare ``git rev-list notes`` would fail::

        fatal: ambiguous argument 'notes': both revision and filename

    The ``refs/heads/`` disambiguation fix in libvcs resolves this by using
    ``refs/heads/notes`` instead of bare ``notes`` in ``rev_list``.  This
    test verifies no fatal error appears and the sync succeeds cleanly.

    Setup: clone from a remote that only has ``master``, then locally
    create a ``notes`` branch and a ``notes/`` directory so that
    ``show-ref`` returns only ``refs/heads/notes`` (no remote ref).
    """
    from libvcs._internal.run import run as libvcs_run

    # Create a bare remote with only master
    remote_dir = tmp_path / "ambiguous_remote"
    remote_dir.mkdir()
    libvcs_run(["git", "init", "--bare"], cwd=remote_dir)

    # Bootstrap with a commit that has a notes/ directory
    bootstrap_dir = tmp_path / "bootstrap"
    libvcs_run(["git", "clone", str(remote_dir), str(bootstrap_dir)])
    notes_dir = bootstrap_dir / "notes"
    notes_dir.mkdir()
    (notes_dir / "readme.txt").write_text("notes content", encoding="utf-8")
    libvcs_run(["git", "add", "notes/readme.txt"], cwd=bootstrap_dir)
    libvcs_run(["git", "commit", "-m", "add notes directory"], cwd=bootstrap_dir)
    libvcs_run(["git", "push", "origin", "master"], cwd=bootstrap_dir)
    shutil.rmtree(bootstrap_dir)

    github_projects = user_path / "github_projects"
    config: dict[str, dict[str, dict[str, t.Any]]] = {
        "~/github_projects/": {
            "ambiguous_repo": {
                "url": f"git+file://{remote_dir}",
                "remotes": {"origin": f"git+file://{remote_dir}"},
                "rev": "notes",
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)

    # Clean up any prior clone
    repo_dir = github_projects / "ambiguous_repo"
    if repo_dir.exists():
        shutil.rmtree(repo_dir)

    # First sync: clone succeeds (lands on master)
    with contextlib.suppress(SystemExit):
        cli(["sync", "ambiguous_repo"])
    capsys.readouterr()  # Discard initial sync output

    # Manually create a local 'notes' branch (no remote tracking ref)
    # so that show-ref won't find refs/remotes/origin/notes
    libvcs_run(["git", "checkout", "-b", "notes"], cwd=repo_dir)
    # Already have notes/ directory from the clone

    # Second sync: with the refs/heads/ disambiguation fix in libvcs,
    # rev_list uses refs/heads/notes instead of bare 'notes', avoiding
    # the ambiguity with the notes/ directory.
    with contextlib.suppress(SystemExit):
        cli(["sync", "ambiguous_repo"])

    result = capsys.readouterr()
    out = result.out
    combined = out + result.err

    # With refs/heads/ disambiguation, the ambiguity should be resolved
    # and no fatal error should occur.
    assert "fatal" not in combined.lower(), (
        f"unexpected fatal error in output: {combined!r}"
    )

    # The repo should sync successfully
    assert "Synced ambiguous_repo" in out, (
        f"expected successful sync message in output: {out!r}"
    )

    # Summary should show success with no failures
    assert "1 synced" in out
    assert "0 failed" in out


class SyncErroredSvnRepoFixture(t.NamedTuple):
    """Tests for vcspull sync when an SVN operation fails."""

    test_id: str
    sync_args: list[str]
    expected_in_out: ExpectedOutput = None
    expected_not_in_out: ExpectedOutput = None
    expected_in_err: ExpectedOutput = None
    expected_not_in_err: ExpectedOutput = None


SYNC_ERRORED_SVN_REPO_FIXTURES: list[SyncErroredSvnRepoFixture] = [
    SyncErroredSvnRepoFixture(
        test_id="svn-deleted-remote-shows-failed",
        sync_args=["my_svn_repo"],
        expected_in_out="Failed syncing",
        expected_not_in_out="Synced my_svn_repo",
    ),
    SyncErroredSvnRepoFixture(
        test_id="svn-deleted-remote-exit-on-error",
        sync_args=["my_svn_repo", "--exit-on-error"],
        expected_in_err=EXIT_ON_ERROR_MSG,
    ),
]


@skip_if_svn_missing
@pytest.mark.parametrize(
    list(SyncErroredSvnRepoFixture._fields),
    SYNC_ERRORED_SVN_REPO_FIXTURES,
    ids=[test.test_id for test in SYNC_ERRORED_SVN_REPO_FIXTURES],
)
def test_sync_errored_svn_repo(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    create_svn_remote_repo: CreateRepoFn,
    test_id: str,
    sync_args: list[str],
    expected_in_out: ExpectedOutput,
    expected_not_in_out: ExpectedOutput,
    expected_in_err: ExpectedOutput,
    expected_not_in_err: ExpectedOutput,
) -> None:
    """Tests for syncing in vcspull when SVN remote becomes unavailable.

    Creates a local SVN repository, syncs (checkout) successfully,
    then deletes the SVN repository and verifies that the next sync
    reports the failure instead of silently succeeding.
    """
    # Use libvcs factory fixture to create an SVN remote with initial content
    svn_remote_dir = create_svn_remote_repo(
        remote_repo_post_init=svn_remote_repo_single_commit_post_init,
    )
    svn_url = f"svn+file://{svn_remote_dir}"

    github_projects = user_path / "github_projects"
    config: dict[str, dict[str, dict[str, t.Any]]] = {
        "~/github_projects/": {
            "my_svn_repo": {
                "url": svn_url,
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)

    # Clean up any prior checkout
    repo_dir = github_projects / "my_svn_repo"
    if repo_dir.exists():
        shutil.rmtree(repo_dir)

    # First sync: svn checkout succeeds
    with contextlib.suppress(SystemExit):
        cli(["sync", "my_svn_repo"])
    capsys.readouterr()  # Discard initial sync output

    # Delete the SVN remote to cause failure on next sync
    shutil.rmtree(svn_remote_dir)

    # Second sync: should show failure
    with contextlib.suppress(SystemExit):
        cli(["sync", *sync_args])

    result = capsys.readouterr()
    out = result.out + result.err
    err = "".join(list(result.err))

    if expected_in_out is not None:
        if isinstance(expected_in_out, str):
            expected_in_out = [expected_in_out]
        for needle in expected_in_out:
            assert needle in out, f"Expected {needle!r} in stdout: {out!r}"

    if expected_not_in_out is not None:
        if isinstance(expected_not_in_out, str):
            expected_not_in_out = [expected_not_in_out]
        for needle in expected_not_in_out:
            assert needle not in out, f"Did not expect {needle!r} in stdout: {out!r}"

    if expected_in_err is not None:
        if isinstance(expected_in_err, str):
            expected_in_err = [expected_in_err]
        for needle in expected_in_err:
            assert needle in err, f"Expected {needle!r} in stderr: {err!r}"

    if expected_not_in_err is not None:
        if isinstance(expected_not_in_err, str):
            expected_not_in_err = [expected_not_in_err]
        for needle in expected_not_in_err:
            assert needle not in err, f"Did not expect {needle!r} in stderr: {err!r}"


class SyncErroredHgRepoFixture(t.NamedTuple):
    """Tests for vcspull sync when an HG operation fails."""

    test_id: str
    sync_args: list[str]
    expected_in_out: ExpectedOutput = None
    expected_not_in_out: ExpectedOutput = None
    expected_in_err: ExpectedOutput = None
    expected_not_in_err: ExpectedOutput = None


SYNC_ERRORED_HG_REPO_FIXTURES: list[SyncErroredHgRepoFixture] = [
    SyncErroredHgRepoFixture(
        test_id="hg-deleted-remote-shows-failed",
        sync_args=["my_hg_repo"],
        expected_in_out="Failed syncing",
        expected_not_in_out="Synced my_hg_repo",
    ),
    SyncErroredHgRepoFixture(
        test_id="hg-deleted-remote-exit-on-error",
        sync_args=["my_hg_repo", "--exit-on-error"],
        expected_in_err=EXIT_ON_ERROR_MSG,
    ),
]


@skip_if_hg_missing
@pytest.mark.parametrize(
    list(SyncErroredHgRepoFixture._fields),
    SYNC_ERRORED_HG_REPO_FIXTURES,
    ids=[test.test_id for test in SYNC_ERRORED_HG_REPO_FIXTURES],
)
def test_sync_errored_hg_repo(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    create_hg_remote_repo: CreateRepoFn,
    test_id: str,
    sync_args: list[str],
    expected_in_out: ExpectedOutput,
    expected_not_in_out: ExpectedOutput,
    expected_in_err: ExpectedOutput,
    expected_not_in_err: ExpectedOutput,
) -> None:
    """Tests for syncing in vcspull when HG remote becomes unavailable.

    Creates a local Mercurial repository, syncs (clone) successfully,
    then deletes the repository and verifies that the next sync
    reports the failure instead of silently succeeding.
    """
    # Use libvcs factory fixture to create an HG remote with initial content
    hg_remote_dir = create_hg_remote_repo(
        remote_repo_post_init=hg_remote_repo_single_commit_post_init,
    )
    hg_url = f"hg+file://{hg_remote_dir}"

    github_projects = user_path / "github_projects"
    config: dict[str, dict[str, dict[str, t.Any]]] = {
        "~/github_projects/": {
            "my_hg_repo": {
                "url": hg_url,
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)

    # Clean up any prior clone
    repo_dir = github_projects / "my_hg_repo"
    if repo_dir.exists():
        shutil.rmtree(repo_dir)

    # First sync: hg clone succeeds
    with contextlib.suppress(SystemExit):
        cli(["sync", "my_hg_repo"])
    capsys.readouterr()  # Discard initial sync output

    # Delete the HG remote to cause failure on next sync
    shutil.rmtree(hg_remote_dir)

    # Second sync: should show failure
    with contextlib.suppress(SystemExit):
        cli(["sync", *sync_args])

    result = capsys.readouterr()
    out = result.out + result.err
    err = "".join(list(result.err))

    if expected_in_out is not None:
        if isinstance(expected_in_out, str):
            expected_in_out = [expected_in_out]
        for needle in expected_in_out:
            assert needle in out, f"Expected {needle!r} in stdout: {out!r}"

    if expected_not_in_out is not None:
        if isinstance(expected_not_in_out, str):
            expected_not_in_out = [expected_not_in_out]
        for needle in expected_not_in_out:
            assert needle not in out, f"Did not expect {needle!r} in stdout: {out!r}"

    if expected_in_err is not None:
        if isinstance(expected_in_err, str):
            expected_in_err = [expected_in_err]
        for needle in expected_in_err:
            assert needle in err, f"Expected {needle!r} in stderr: {err!r}"

    if expected_not_in_err is not None:
        if isinstance(expected_not_in_err, str):
            expected_not_in_err = [expected_not_in_err]
        for needle in expected_not_in_err:
            assert needle not in err, f"Did not expect {needle!r} in stderr: {err!r}"


SYNC_ALL_FAIL_FIXTURES: list[SyncErroredRepoFixture] = [
    SyncErroredRepoFixture(
        test_id="two-git-repos-all-fail",
        sync_args=["my_errored_repo_a", "my_errored_repo_b"],
        expected_in_out=[
            "Failed syncing my_errored_repo_a",
            "Failed syncing my_errored_repo_b",
            "0 synced",
            "2 failed",
        ],
        expected_not_in_out="Synced",
    ),
    SyncErroredRepoFixture(
        test_id="two-git-repos-all-fail-exit-on-error",
        sync_args=["my_errored_repo_a", "my_errored_repo_b", "--exit-on-error"],
        expected_in_out="Failed syncing my_errored_repo_a",
        expected_not_in_out="my_errored_repo_b",
        expected_in_err=EXIT_ON_ERROR_MSG,
    ),
]


@pytest.mark.parametrize(
    list(SyncErroredRepoFixture._fields),
    SYNC_ALL_FAIL_FIXTURES,
    ids=[test.test_id for test in SYNC_ALL_FAIL_FIXTURES],
)
def test_sync_all_repos_fail(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    test_id: str,
    sync_args: list[str],
    expected_in_out: ExpectedOutput,
    expected_not_in_out: ExpectedOutput,
    expected_in_err: ExpectedOutput,
    expected_not_in_err: ExpectedOutput,
) -> None:
    """Tests for syncing when every repo in a multi-repo sync fails.

    Creates two bare git remotes, clones both successfully, resets both
    local clones behind, then deletes both remotes so every fetch fails.
    """
    from libvcs._internal.run import run as libvcs_run

    github_projects = user_path / "github_projects"

    # Create two bare remotes, each with two commits
    remote_dirs: dict[str, pathlib.Path] = {}
    for suffix in ("a", "b"):
        remote_dir = tmp_path / f"errored_remote_{suffix}"
        remote_dir.mkdir()
        libvcs_run(["git", "init", "--bare"], cwd=remote_dir)

        bootstrap_dir = tmp_path / f"bootstrap_{suffix}"
        libvcs_run(["git", "clone", str(remote_dir), str(bootstrap_dir)])
        (bootstrap_dir / "initial.txt").write_text("init", encoding="utf-8")
        libvcs_run(["git", "add", "initial.txt"], cwd=bootstrap_dir)
        libvcs_run(["git", "commit", "-m", "initial commit"], cwd=bootstrap_dir)
        libvcs_run(["git", "push", "origin", "master"], cwd=bootstrap_dir)

        (bootstrap_dir / "second.txt").write_text("second", encoding="utf-8")
        libvcs_run(["git", "add", "second.txt"], cwd=bootstrap_dir)
        libvcs_run(["git", "commit", "-m", "second commit"], cwd=bootstrap_dir)
        libvcs_run(["git", "push", "origin", "master"], cwd=bootstrap_dir)
        shutil.rmtree(bootstrap_dir)

        remote_dirs[suffix] = remote_dir

    config: dict[str, dict[str, dict[str, t.Any]]] = {
        "~/github_projects/": {
            "my_errored_repo_a": {
                "url": f"git+file://{remote_dirs['a']}",
                "remotes": {"origin": f"git+file://{remote_dirs['a']}"},
            },
            "my_errored_repo_b": {
                "url": f"git+file://{remote_dirs['b']}",
                "remotes": {"origin": f"git+file://{remote_dirs['b']}"},
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)

    # Clean up any prior clones
    for repo_name in ("my_errored_repo_a", "my_errored_repo_b"):
        repo_dir = github_projects / repo_name
        if repo_dir.exists():
            shutil.rmtree(repo_dir)

    # First sync: clone both repos successfully
    with contextlib.suppress(SystemExit):
        cli(["sync", "my_errored_repo_a", "my_errored_repo_b"])
    capsys.readouterr()  # Discard initial sync output

    # Reset both local clones back one commit to create "behind" state
    for repo_name in ("my_errored_repo_a", "my_errored_repo_b"):
        repo_dir = github_projects / repo_name
        libvcs_run(["git", "reset", "--hard", "HEAD^"], cwd=repo_dir)

    # Delete both remotes to cause fetch failure on next sync
    for remote_dir in remote_dirs.values():
        shutil.rmtree(remote_dir)

    # Second sync: both should fail
    with contextlib.suppress(SystemExit):
        cli(["sync", *sync_args])

    result = capsys.readouterr()
    out = result.out + result.err
    err = "".join(list(result.err))

    if expected_in_out is not None:
        if isinstance(expected_in_out, str):
            expected_in_out = [expected_in_out]
        for needle in expected_in_out:
            assert needle in out, f"Expected {needle!r} in stdout: {out!r}"

    if expected_not_in_out is not None:
        if isinstance(expected_not_in_out, str):
            expected_not_in_out = [expected_not_in_out]
        for needle in expected_not_in_out:
            assert needle not in out, f"Did not expect {needle!r} in stdout: {out!r}"

    if expected_in_err is not None:
        if isinstance(expected_in_err, str):
            expected_in_err = [expected_in_err]
        for needle in expected_in_err:
            assert needle in err, f"Expected {needle!r} in stderr: {err!r}"

    if expected_not_in_err is not None:
        if isinstance(expected_not_in_err, str):
            expected_not_in_err = [expected_not_in_err]
        for needle in expected_not_in_err:
            assert needle not in err, f"Did not expect {needle!r} in stderr: {err!r}"


SYNC_CROSS_VCS_MIXED_FIXTURES: list[SyncErroredRepoFixture] = [
    SyncErroredRepoFixture(
        test_id="git-ok-svn-fails",
        sync_args=["my_git_repo", "my_svn_repo"],
        expected_in_out=[
            "Synced my_git_repo",
            "Failed syncing my_svn_repo",
            "1 synced",
            "1 failed",
        ],
    ),
    SyncErroredRepoFixture(
        test_id="git-ok-svn-fails-exit-on-error",
        sync_args=["my_svn_repo", "my_git_repo", "--exit-on-error"],
        expected_in_out="Failed syncing my_svn_repo",
        expected_not_in_out="Synced my_git_repo",
        expected_in_err=EXIT_ON_ERROR_MSG,
    ),
]


@pytest.mark.skipif(not shutil.which("svn"), reason="svn not installed")
@pytest.mark.skipif(not shutil.which("svnadmin"), reason="svnadmin not installed")
@pytest.mark.parametrize(
    list(SyncErroredRepoFixture._fields),
    SYNC_CROSS_VCS_MIXED_FIXTURES,
    ids=[test.test_id for test in SYNC_CROSS_VCS_MIXED_FIXTURES],
)
def test_sync_cross_vcs_mixed_failure(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
    test_id: str,
    sync_args: list[str],
    expected_in_out: ExpectedOutput,
    expected_not_in_out: ExpectedOutput,
    expected_in_err: ExpectedOutput,
    expected_not_in_err: ExpectedOutput,
) -> None:
    """Tests for syncing when git succeeds but SVN fails in the same run.

    Uses the libvcs git_repo fixture for the good repo, creates an SVN remote
    that gets deleted after initial sync to trigger failure.
    """
    import subprocess

    github_projects = user_path / "github_projects"
    good_git_url = f"git+file://{git_repo.path}"

    # Create an SVN repository
    svn_remote_dir = tmp_path / "svn_remote"
    subprocess.run(
        ["svnadmin", "create", str(svn_remote_dir)],
        check=True,
        capture_output=True,
    )

    import_dir = tmp_path / "svn_import"
    import_dir.mkdir()
    (import_dir / "initial.txt").write_text("init", encoding="utf-8")
    subprocess.run(
        [
            "svn",
            "import",
            str(import_dir),
            f"file://{svn_remote_dir}/trunk",
            "-m",
            "initial import",
        ],
        check=True,
        capture_output=True,
    )
    shutil.rmtree(import_dir)

    svn_url = f"svn+file://{svn_remote_dir}/trunk"

    config: dict[str, dict[str, dict[str, t.Any]]] = {
        "~/github_projects/": {
            "my_git_repo": {
                "url": good_git_url,
                "remotes": {"origin": good_git_url},
            },
            "my_svn_repo": {
                "url": svn_url,
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)

    # Clean up any prior checkouts
    for repo_name in ("my_git_repo", "my_svn_repo"):
        repo_dir = github_projects / repo_name
        if repo_dir.exists():
            shutil.rmtree(repo_dir)

    # First sync: clone both repos successfully
    with contextlib.suppress(SystemExit):
        cli(["sync", "my_git_repo", "my_svn_repo"])
    capsys.readouterr()  # Discard initial sync output

    # Delete the SVN remote to cause failure on next sync
    shutil.rmtree(svn_remote_dir)

    # Second sync: git succeeds, SVN fails
    with contextlib.suppress(SystemExit):
        cli(["sync", *sync_args])

    result = capsys.readouterr()
    out = result.out + result.err
    err = "".join(list(result.err))

    if expected_in_out is not None:
        if isinstance(expected_in_out, str):
            expected_in_out = [expected_in_out]
        for needle in expected_in_out:
            assert needle in out, f"Expected {needle!r} in stdout: {out!r}"

    if expected_not_in_out is not None:
        if isinstance(expected_not_in_out, str):
            expected_not_in_out = [expected_not_in_out]
        for needle in expected_not_in_out:
            assert needle not in out, f"Did not expect {needle!r} in stdout: {out!r}"

    if expected_in_err is not None:
        if isinstance(expected_in_err, str):
            expected_in_err = [expected_in_err]
        for needle in expected_in_err:
            assert needle in err, f"Expected {needle!r} in stderr: {err!r}"

    if expected_not_in_err is not None:
        if isinstance(expected_not_in_err, str):
            expected_not_in_err = [expected_not_in_err]
        for needle in expected_not_in_err:
            assert needle not in err, f"Did not expect {needle!r} in stderr: {err!r}"


@pytest.mark.parametrize(
    list(CLINegativeFixture._fields),
    CLI_NEGATIVE_FIXTURES,
    ids=[fixture.test_id for fixture in CLI_NEGATIVE_FIXTURES],
)
def test_cli_negative_flows(
    test_id: str,
    cli_args: list[str],
    scenario: t.Literal["discover-non-dict-config", "status-missing-git"],
    expected_stderr_fragment: str | None,
    expected_stdout_fragment: str | None,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise common CLI error flows without raising."""
    import logging
    import subprocess

    import yaml

    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    if scenario == "discover-non-dict-config":
        scan_dir = tmp_path / "scan"
        scan_dir.mkdir(parents=True, exist_ok=True)
        config_file = tmp_path / "config.yaml"
        config_file.write_text("[]\n", encoding="utf-8")

        with contextlib.suppress(SystemExit):
            cli([*cli_args, str(scan_dir), "--file", str(config_file)])
    else:
        workspace_dir = tmp_path / "workspace"
        repo_dir = workspace_dir / "project"
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / ".git").mkdir()

        config_file = tmp_path / "status.yaml"
        write_config(
            config_file,
            yaml.dump(
                {
                    "~/workspace/": {
                        "project": {
                            "url": "git+https://example.com/project.git",
                            "path": str(repo_dir),
                        },
                    },
                },
            ),
        )

        def _missing_git(
            cmd: list[str],
            **kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            if cmd and cmd[0] == "git":
                error_message = "git not installed"
                raise FileNotFoundError(error_message)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr("vcspull.cli.status.subprocess.run", _missing_git)

        with contextlib.suppress(SystemExit):
            cli([*cli_args, "--file", str(config_file)])

    captured = capsys.readouterr()

    if expected_stderr_fragment is not None:
        assert expected_stderr_fragment in captured.err

    if expected_stdout_fragment is not None:
        assert expected_stdout_fragment in captured.out


class DryRunPlanFixture(t.NamedTuple):
    """Fixture for Terraform-style dry-run plan output."""

    test_id: str
    cli_args: list[str]
    pre_sync: bool = False
    expected_contains: list[str] | None = None
    expected_not_contains: list[str] | None = None
    repository_names: tuple[str, ...] = ("my_git_repo",)
    force_tty: bool = False
    plan_entries: list[PlanEntry] | None = None
    plan_summary: PlanSummary | None = None
    set_no_color: bool = True
    xfail: bool = False


DRY_RUN_PLAN_FIXTURES: list[DryRunPlanFixture] = [
    DryRunPlanFixture(
        test_id="clone-default",
        cli_args=["sync", "--dry-run", "my_git_repo"],
        expected_contains=[
            "Plan: 1 to clone (+)",
            "+ my_git_repo",
            "missing",
        ],
    ),
    DryRunPlanFixture(
        test_id="summary-only",
        cli_args=["sync", "--dry-run", "--summary-only", "my_git_repo"],
        expected_contains=["Plan: 1 to clone (+)"],
        expected_not_contains=["~/github_projects/", "Tip:"],
    ),
    DryRunPlanFixture(
        test_id="unchanged-show",
        cli_args=["sync", "--dry-run", "--show-unchanged", "my_git_repo"],
        pre_sync=True,
        expected_contains=["Plan: 0 to clone (+)", "✓ my_git_repo"],
    ),
    DryRunPlanFixture(
        test_id="unchanged-implicit-filter",
        cli_args=["sync", "--dry-run", "my_git_repo"],
        pre_sync=True,
        expected_contains=["Plan: 0 to clone (+)", "✓ my_git_repo"],
    ),
    DryRunPlanFixture(
        test_id="long-format",
        cli_args=["sync", "--dry-run", "--long", "repo-long"],
        expected_contains=[
            "Plan: 1 to clone (+)",
            "+ repo-long",
            "url: git+https://example.com/repo-long.git",
        ],
        repository_names=("repo-long",),
        plan_entries=[
            PlanEntry(
                name="repo-long",
                path="~/github_projects/repo-long",
                workspace_root="~/github_projects/",
                action=PlanAction.CLONE,
                detail="missing",
                url="git+https://example.com/repo-long.git",
            ),
        ],
    ),
    DryRunPlanFixture(
        test_id="relative-paths",
        cli_args=["sync", "--dry-run", "--relative-paths", "repo-rel"],
        expected_contains=[
            "Plan: 0 to clone (+), 1 to update (~)",
            "~ repo-rel",
            "repo-rel  remote state unknown; use --fetch",
        ],
        expected_not_contains=["~/github_projects/repo-rel"],
        repository_names=("repo-rel",),
        plan_entries=[
            PlanEntry(
                name="repo-rel",
                path="~/github_projects/repo-rel",
                workspace_root="~/github_projects/",
                action=PlanAction.UPDATE,
                detail="remote state unknown; use --fetch",
            ),
        ],
    ),
    DryRunPlanFixture(
        test_id="offline-detail",
        cli_args=["sync", "--dry-run", "--offline", "repo-offline"],
        expected_contains=[
            "Plan: 0 to clone (+), 1 to update (~)",
            "~ repo-offline",
            "remote state unknown (offline)",
        ],
        repository_names=("repo-offline",),
        plan_entries=[
            PlanEntry(
                name="repo-offline",
                path="~/github_projects/repo-offline",
                workspace_root="~/github_projects/",
                action=PlanAction.UPDATE,
                detail="remote state unknown (offline)",
            ),
        ],
    ),
]


@pytest.mark.parametrize(
    list(DryRunPlanFixture._fields),
    DRY_RUN_PLAN_FIXTURES,
    ids=[fixture.test_id for fixture in DRY_RUN_PLAN_FIXTURES],
)
def test_sync_dry_run_plan_human(
    test_id: str,
    cli_args: list[str],
    pre_sync: bool,
    expected_contains: list[str] | None,
    expected_not_contains: list[str] | None,
    repository_names: tuple[str, ...],
    force_tty: bool,
    plan_entries: list[PlanEntry] | None,
    plan_summary: PlanSummary | None,
    set_no_color: bool,
    xfail: bool,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
) -> None:
    """Validate human-readable plan output variants."""
    if xfail:
        request.applymarker(
            pytest.mark.xfail(
                reason="explicit filter patterns do not yet auto-show unchanged repos",
            ),
        )
    if set_no_color:
        monkeypatch.setenv("NO_COLOR", "1")

    config: ConfigData = {"~/github_projects/": {}}
    for name in repository_names:
        config["~/github_projects/"][name] = {
            "url": f"git+file://{git_repo.path}",
            "remotes": {"origin": f"git+file://{git_repo.path}"},
        }

    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)

    workspace_root = pathlib.Path(user_path) / "github_projects"
    for name in repository_names:
        candidate = workspace_root / name
        if candidate.exists():
            shutil.rmtree(candidate)

    if force_tty:
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    if pre_sync:
        with contextlib.suppress(SystemExit):
            cli(["sync", repository_names[0]])

    if plan_entries is not None:
        for entry in plan_entries:
            entry.path = str(workspace_root / entry.name)
        computed_summary = plan_summary
        if computed_summary is None:
            computed_summary = PlanSummary(
                clone=sum(entry.action is PlanAction.CLONE for entry in plan_entries),
                update=sum(entry.action is PlanAction.UPDATE for entry in plan_entries),
                unchanged=sum(
                    entry.action is PlanAction.UNCHANGED for entry in plan_entries
                ),
                blocked=sum(
                    entry.action is PlanAction.BLOCKED for entry in plan_entries
                ),
                errors=sum(entry.action is PlanAction.ERROR for entry in plan_entries),
            )

        def _fake_plan(*args: object, **kwargs: object) -> PlanResult:
            return PlanResult(entries=plan_entries, summary=computed_summary)

        monkeypatch.setattr(sync_module, "_build_plan_result", _fake_plan)

    with contextlib.suppress(SystemExit):
        cli(cli_args)

    captured = capsys.readouterr()
    output = f"{captured.out}{captured.err}"

    if expected_contains:
        for needle in expected_contains:
            assert needle in output

    if expected_not_contains:
        for needle in expected_not_contains:
            assert needle not in output


class DryRunPlanMachineFixture(t.NamedTuple):
    """Fixture for JSON/NDJSON plan output."""

    test_id: str
    cli_args: list[str]
    mode: t.Literal["json", "ndjson"]
    expected_summary: dict[str, int]
    repository_names: tuple[str, ...] = ("my_git_repo",)
    pre_sync: bool = True
    plan_entries: list[PlanEntry] | None = None
    plan_summary: PlanSummary | None = None
    expected_operation_subset: OperationSubset | None = None


DRY_RUN_PLAN_MACHINE_FIXTURES: list[DryRunPlanMachineFixture] = [
    DryRunPlanMachineFixture(
        test_id="json-summary",
        cli_args=["sync", "--dry-run", "--json", "--show-unchanged", "my_git_repo"],
        mode="json",
        expected_summary={
            "clone": 0,
            "update": 0,
            "unchanged": 1,
            "blocked": 0,
            "errors": 0,
        },
    ),
    DryRunPlanMachineFixture(
        test_id="ndjson-summary",
        cli_args=["sync", "--dry-run", "--ndjson", "--show-unchanged", "my_git_repo"],
        mode="ndjson",
        expected_summary={
            "clone": 0,
            "update": 0,
            "unchanged": 1,
            "blocked": 0,
            "errors": 0,
        },
    ),
    DryRunPlanMachineFixture(
        test_id="json-operation-fields",
        cli_args=["sync", "--dry-run", "--json", "repo-json"],
        mode="json",
        expected_summary={
            "clone": 0,
            "update": 1,
            "unchanged": 0,
            "blocked": 0,
            "errors": 0,
        },
        repository_names=("repo-json",),
        pre_sync=False,
        plan_entries=[
            PlanEntry(
                name="repo-json",
                path="~/github_projects/repo-json",
                workspace_root="~/github_projects/",
                action=PlanAction.UPDATE,
                detail="behind 2",
                ahead=0,
                behind=2,
                branch="main",
                remote_branch="origin/main",
            ),
        ],
        expected_operation_subset={
            "name": "repo-json",
            "detail": "behind 2",
            "behind": 2,
            "branch": "main",
        },
    ),
    DryRunPlanMachineFixture(
        test_id="ndjson-operation-fields",
        cli_args=["sync", "--dry-run", "--ndjson", "repo-ndjson"],
        mode="ndjson",
        expected_summary={
            "clone": 1,
            "update": 0,
            "unchanged": 0,
            "blocked": 0,
            "errors": 0,
        },
        repository_names=("repo-ndjson",),
        pre_sync=False,
        plan_entries=[
            PlanEntry(
                name="repo-ndjson",
                path="~/github_projects/repo-ndjson",
                workspace_root="~/github_projects/",
                action=PlanAction.CLONE,
                detail="missing",
                url="git+https://example.com/repo-ndjson.git",
            ),
        ],
        expected_operation_subset={
            "name": "repo-ndjson",
            "action": "clone",
            "url": "git+https://example.com/repo-ndjson.git",
        },
    ),
]


@pytest.mark.parametrize(
    list(DryRunPlanMachineFixture._fields),
    DRY_RUN_PLAN_MACHINE_FIXTURES,
    ids=[fixture.test_id for fixture in DRY_RUN_PLAN_MACHINE_FIXTURES],
)
def test_sync_dry_run_plan_machine(
    test_id: str,
    cli_args: list[str],
    mode: t.Literal["json", "ndjson"],
    expected_summary: dict[str, int],
    repository_names: tuple[str, ...],
    pre_sync: bool,
    plan_entries: list[PlanEntry] | None,
    plan_summary: PlanSummary | None,
    expected_operation_subset: OperationSubset | None,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
) -> None:
    """Validate machine-readable plan parity."""
    monkeypatch.setenv("NO_COLOR", "1")

    config: ConfigData = {"~/github_projects/": {}}
    for name in repository_names:
        config["~/github_projects/"][name] = {
            "url": f"git+file://{git_repo.path}",
            "remotes": {"origin": f"git+file://{git_repo.path}"},
        }

    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)

    workspace_root = pathlib.Path(user_path) / "github_projects"
    for name in repository_names:
        candidate = workspace_root / name
        if candidate.exists():
            shutil.rmtree(candidate)

    if pre_sync:
        with contextlib.suppress(SystemExit):
            cli(["sync", repository_names[0]])
        capsys.readouterr()

    if plan_entries is not None:
        for entry in plan_entries:
            entry.path = str(workspace_root / entry.name)
        computed_summary = plan_summary
        if computed_summary is None:
            computed_summary = PlanSummary(
                clone=sum(entry.action is PlanAction.CLONE for entry in plan_entries),
                update=sum(entry.action is PlanAction.UPDATE for entry in plan_entries),
                unchanged=sum(
                    entry.action is PlanAction.UNCHANGED for entry in plan_entries
                ),
                blocked=sum(
                    entry.action is PlanAction.BLOCKED for entry in plan_entries
                ),
                errors=sum(entry.action is PlanAction.ERROR for entry in plan_entries),
            )

        def _fake_plan(*args: object, **kwargs: object) -> PlanResult:
            return PlanResult(entries=plan_entries, summary=computed_summary)

        monkeypatch.setattr(sync_module, "_build_plan_result", _fake_plan)

    with contextlib.suppress(SystemExit):
        cli(cli_args)

    captured = capsys.readouterr()

    if mode == "json":
        # JSON mode: flat array of entries followed by summary
        events = json.loads(captured.out)
        assert isinstance(events, list), "Expected JSON array"
        summary = events[-1]
    else:
        events = [
            json.loads(line) for line in captured.out.splitlines() if line.strip()
        ]
        assert events, "Expected NDJSON payload"
        summary = events[-1]

    if expected_operation_subset:
        operation_payload = next(
            (event for event in events if event.get("type") == "operation"),
            None,
        )
        assert operation_payload is not None
        for key, value in expected_operation_subset.items():
            assert operation_payload[key] == value

    assert summary["clone"] == expected_summary["clone"]
    assert summary["update"] == expected_summary["update"]
    assert summary["unchanged"] == expected_summary["unchanged"]
    assert summary["blocked"] == expected_summary["blocked"]
    assert summary["errors"] == expected_summary["errors"]


def test_sync_dry_run_plan_progress(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
) -> None:
    """TTY dry-run should surface a live progress line."""
    config = {
        "~/github_projects/": {
            "repo_one": {
                "url": f"git+file://{git_repo.path}",
                "remotes": {"origin": f"git+file://{git_repo.path}"},
            },
            "repo_two": {
                "url": f"git+file://{git_repo.path}",
                "remotes": {"origin": f"git+file://{git_repo.path}"},
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    workspace_root = pathlib.Path(user_path) / "github_projects"
    for name in ("repo_one", "repo_two"):
        candidate = workspace_root / name
        if candidate.exists():
            shutil.rmtree(candidate)

    with contextlib.suppress(SystemExit):
        cli(["sync", "--dry-run", "repo_*"])

    captured = capsys.readouterr()
    output = f"{captured.out}{captured.err}"
    assert "Progress:" in output
    assert "Plan:" in output


def test_sync_unmatched_pattern_counts_in_summary(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
) -> None:
    """Unmatched patterns should count as failures in the sync summary.

    When a user runs ``vcspull sync my_git_project not_in_config``, the
    ``not_in_config`` pattern matches no repository.  Currently a "no repo
    found" message is logged but the summary says ``0 failed``.  The summary
    should reflect the unmatched pattern as a failure so the user can see
    at a glance that something was missed.
    """
    config = {
        "~/github_projects/": {
            "my_git_project": {
                "url": f"git+file://{git_repo.path}",
                "remotes": {"test_remote": f"git+file://{git_repo.path}"},
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.INFO)

    with contextlib.suppress(SystemExit):
        cli(["sync", "my_git_project", "not_in_config"])

    captured = capsys.readouterr()
    output = "".join([*caplog.messages, captured.out, captured.err])

    # The unmatched pattern should appear in the output
    assert "not_in_config" in output

    # Summary should reflect the unmatched pattern separately
    assert "1 unmatched" in output
    assert "1 synced" in output
    assert "0 failed" in output


def test_sync_all_patterns_unmatched_emits_summary(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
) -> None:
    """Summary should be emitted even when ALL patterns are unmatched.

    When every pattern fails to match a repo (``total_repos == 0``), the early
    return must still emit a summary event with the correct failure count so
    both human-readable and machine-readable consumers see a summary.
    """
    config = {
        "~/github_projects/": {
            "my_git_project": {
                "url": f"git+file://{git_repo.path}",
                "remotes": {"test_remote": f"git+file://{git_repo.path}"},
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.INFO)

    with contextlib.suppress(SystemExit):
        cli(["sync", "not_in_config1", "not_in_config2"])

    captured = capsys.readouterr()
    output = "".join([*caplog.messages, captured.out, captured.err])

    # Both unmatched patterns should appear in the output
    assert "not_in_config1" in output
    assert "not_in_config2" in output

    # Summary should reflect unmatched patterns separately
    assert "2 unmatched" in output
    assert "0 failed" in output
    assert "0 synced" in output


class SyncUnmatchedExitOnErrorFixture(t.NamedTuple):
    """Tests for vcspull sync --exit-on-error when patterns don't match."""

    test_id: str
    sync_args: list[str]
    expected_exit_code: int
    expected_in_out: ExpectedOutput = None
    expected_not_in_out: ExpectedOutput = None
    expected_in_err: ExpectedOutput = None


SYNC_UNMATCHED_EXIT_ON_ERROR_FIXTURES: list[SyncUnmatchedExitOnErrorFixture] = [
    SyncUnmatchedExitOnErrorFixture(
        test_id="all-unmatched-exit-on-error",
        sync_args=["--exit-on-error", "not_in_config1", "not_in_config2"],
        expected_exit_code=1,
        expected_in_out="2 unmatched",
        expected_in_err=EXIT_ON_ERROR_MSG,
    ),
    SyncUnmatchedExitOnErrorFixture(
        test_id="mixed-unmatched-exit-on-error",
        sync_args=["--exit-on-error", "my_git_project", "not_in_config"],
        expected_exit_code=1,
        expected_in_out=["1 synced", "1 unmatched"],
        expected_in_err=EXIT_ON_ERROR_MSG,
    ),
]


@pytest.mark.parametrize(
    list(SyncUnmatchedExitOnErrorFixture._fields),
    SYNC_UNMATCHED_EXIT_ON_ERROR_FIXTURES,
    ids=[test.test_id for test in SYNC_UNMATCHED_EXIT_ON_ERROR_FIXTURES],
)
def test_sync_unmatched_exit_on_error(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
    test_id: str,
    sync_args: list[str],
    expected_exit_code: int,
    expected_in_out: ExpectedOutput,
    expected_not_in_out: ExpectedOutput,
    expected_in_err: ExpectedOutput,
) -> None:
    """Tests that --exit-on-error causes non-zero exit on unmatched patterns.

    When --exit-on-error is set and patterns don't match any repo, the
    process should exit non-zero so automation scripts can detect the problem.
    """
    config = {
        "~/github_projects/": {
            "my_git_project": {
                "url": f"git+file://{git_repo.path}",
                "remotes": {"test_remote": f"git+file://{git_repo.path}"},
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)

    exit_code = 0
    try:
        cli(["sync", *sync_args])
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else 1

    assert exit_code == expected_exit_code

    result = capsys.readouterr()
    out = result.out
    err = result.err

    if expected_in_out is not None:
        if isinstance(expected_in_out, str):
            expected_in_out = [expected_in_out]
        for needle in expected_in_out:
            assert needle in out, f"Expected {needle!r} in stdout: {out!r}"

    if expected_not_in_out is not None:
        if isinstance(expected_not_in_out, str):
            expected_not_in_out = [expected_not_in_out]
        for needle in expected_not_in_out:
            assert needle not in out, f"Did not expect {needle!r} in stdout: {out!r}"

    if expected_in_err is not None:
        if isinstance(expected_in_err, str):
            expected_in_err = [expected_in_err]
        for needle in expected_in_err:
            assert needle in err, f"Expected {needle!r} in stderr: {err!r}"


def test_sync_unmatched_pattern_no_duplicate_log(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
    config_path: pathlib.Path,
    git_repo: GitSync,
) -> None:
    """Regression test: unmatched patterns produce exactly one message.

    Previously the unmatched-pattern path called both ``log.info()`` and
    ``formatter.emit_text()``, producing duplicate output.  The
    ``log.info()`` was downgraded to ``log.debug()`` so only the styled
    ``✗`` line is visible to the user.
    """
    config = {
        "~/github_projects/": {
            "my_git_project": {
                "url": f"git+file://{git_repo.path}",
                "remotes": {"test_remote": f"git+file://{git_repo.path}"},
            },
        },
    }
    yaml_config = config_path / ".vcspull.yaml"
    write_config(yaml_config, yaml.dump(config, default_flow_style=False))

    monkeypatch.chdir(tmp_path)

    with contextlib.suppress(SystemExit):
        cli(["sync", "my_git_project", "not_in_config"])

    result = capsys.readouterr()
    out = result.out + result.err

    # Strip ANSI codes for counting
    plain = re.sub(r"\x1b\[[0-9;]*m", "", out)

    # The "No repo found" message should appear exactly once (the styled ✗ line)
    no_repo_msg = 'No repo found in config(s) for "not_in_config"'
    count = plain.count(no_repo_msg)
    assert count == 1, (
        f"expected 'No repo found' message exactly once, got {count} times "
        f"in output: {plain!r}"
    )


def test_sync_human_output_redacts_repo_paths(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    user_path: pathlib.Path,
) -> None:
    """Synced log lines should collapse repo paths via PrivatePath."""
    repo_path = user_path / "repos" / "private"
    repo_path.mkdir(parents=True, exist_ok=True)

    repo_config = {
        "name": "private",
        "url": "git+https://example.com/private.git",
        "path": str(repo_path),
        "workspace_root": "~/repos/",
    }

    monkeypatch.setattr(
        sync_module,
        "load_scoped_configs",
        lambda _paths, **_kwargs: [repo_config],
    )

    monkeypatch.setattr(
        sync_module,
        "_sync_repo_with_watchdog",
        lambda _repo, **_kwargs: sync_module._SyncOutcome(
            status="synced",
            result=SyncResult(),
        ),
    )

    sync_module.sync(
        repo_patterns=[repo_config["name"]],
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
    )

    captured = capsys.readouterr()
    expected_path = str(PrivatePath(repo_path))
    assert expected_path in captured.out


def _exit_status_with_closed_stdout(args: list[str]) -> object:
    """Run *args* while standard output is a pipe that nobody reads."""
    reader, writer = os.pipe()
    os.close(reader)
    with (
        os.fdopen(writer, "w", encoding="utf-8") as stream,
        contextlib.redirect_stdout(stream),
    ):
        try:
            cli(args)
        except SystemExit as error:
            return error.code
    return 0


@pytest.mark.parametrize(
    "command",
    [
        "list",
        "list --json",
        "list --ndjson",
        "search flask",
        "status",
        "sync --all --dry-run",
        "fmt",
        "config ls",
        "facts",
        "facts --json",
        "worktree",
        "--help",
    ],
)
def test_closed_pipe_ends_quietly(
    command: str,
    user_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``vcspull list | head`` succeeds once ``head`` has read enough."""
    write_config(
        user_path / ".vcspull.yaml",
        "~/code/:\n  flask: git+https://github.com/pallets/flask.git\n",
    )

    status = _exit_status_with_closed_stdout(command.split())

    assert (status, capsys.readouterr().err) == (0, "")


def test_output_is_readable_in_any_encoding(tmp_path: pathlib.Path) -> None:
    """A sync used to stop at the first ``✓`` that the encoding lacks."""
    config = f"{tmp_path}/code/:\n  café: git+https://github.com/pallets/flask.git\n"
    write_config(tmp_path / "repos.yaml", config)
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            "from vcspull.cli import cli; cli()",
            *("list", "--file", str(tmp_path / "repos.yaml")),
        ],
        env={**os.environ, "PYTHONIOENCODING": "ascii"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert (process.returncode, process.stderr) == (0, "")
    assert process.stdout == f"? caf? ? {tmp_path}/code/caf?\n"


def test_import_needs_no_home_directory() -> None:
    """A service account may have none."""
    code = (
        "import os, pwd; del os.environ['HOME']; pwd.getpwuid = {}.__getitem__; "
        "import vcspull.config"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.parametrize("jobs", ["1", "2"])
def test_closed_pipe_does_not_stop_a_sync(
    jobs: str,
    tmp_path: pathlib.Path,
    create_git_remote_repo: CreateRepoFn,
) -> None:
    """Every repository is synced, and a failure still sets the exit status."""
    remote = create_git_remote_repo(
        remote_repo_post_init=git_remote_repo_single_commit_post_init
    )
    # Two workers that both create the workspace root can collide.
    (tmp_path / "code").mkdir()
    config_file = write_config(
        tmp_path / "repos.yaml",
        f"{tmp_path}/code/:\n"
        f"  first: git+file://{remote}\n"
        f"  second: git+file://{remote}\n"
        f"  third: git+file://{remote}-missing\n",
    )

    status = _exit_status_with_closed_stdout(
        ["sync", "--all", "--jobs", jobs, "-x", "--file", str(config_file)]
    )

    assert (tmp_path / "code" / "first" / "testfile.test").is_file()
    assert (tmp_path / "code" / "second" / "testfile.test").is_file()
    assert status == 1


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("list", 0),
        ("list --file nope.yaml", 1),
        ("sync --all -x --file unreachable.yaml", 1),
        ("import github octocat", 2),
        ("list --nope", 2),
    ],
)
def test_closed_stderr_keeps_the_exit_status(
    command: str,
    expected: int,
    tmp_path: pathlib.Path,
) -> None:
    """``2>&1 | head`` ends with the status the command has without it."""
    write_config(
        tmp_path / "unreachable.yaml",
        f"{tmp_path}/code/:\n  flask: git+file://{tmp_path}/missing\n",
    )
    reader, writer = os.pipe()
    os.close(reader)

    # Python flushes both streams after cli() returns, so it takes a process.
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            "from vcspull.cli import cli; cli()",
            *command.split(),
        ],
        stdout=writer,
        stderr=writer,
        cwd=tmp_path,
        check=False,
    )
    os.close(writer)

    assert process.returncode == expected


def _checkout_with_remote(path: pathlib.Path) -> pathlib.Path:
    """Create a Git repository at *path* that names where it came from."""
    subprocess.run(["git", "init", "--quiet", str(path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "remote",
            "add",
            "origin",
            "https://github.com/pallets/flask.git",
        ],
        check=True,
    )
    return path


class _Terminal(io.StringIO):
    """Standard input that someone types into."""

    def isatty(self) -> bool:
        """Return ``True``, as a terminal does."""
        return True


@pytest.mark.parametrize("command", ["discover", "add"])
def test_closed_pipe_stops_before_a_question_nobody_can_see(
    command: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``vcspull discover ~/code | head`` says why it stops, and writes nothing."""
    config_file = tmp_path / "repos.yaml"
    checkout = _checkout_with_remote(tmp_path / "code" / "flask")
    target = checkout if command == "add" else checkout.parent
    # Fake a terminal: vcspull asks nobody else.
    monkeypatch.setattr("sys.stdin", _Terminal("y\n"))

    status = _exit_status_with_closed_stdout(
        [command, str(target), "--file", str(config_file)]
    )

    assert status == 1
    assert capsys.readouterr().err == (
        "vcspull: cannot ask for confirmation, because the reader of the output "
        "closed the pipe; use --yes to skip the question\n"
    )
    assert not config_file.exists()


@pytest.mark.parametrize("command", ["discover", "add"])
@pytest.mark.parametrize("piped", ["y\n", "", None])
def test_question_needs_a_terminal(
    piped: str | None,
    command: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``yes | vcspull discover ~/code`` adds nothing and leaves the input alone."""
    config_file = tmp_path / "repos.yaml"
    checkout = _checkout_with_remote(tmp_path / "code" / "flask")
    target = checkout if command == "add" else checkout.parent
    # Replace stdin: pytest closes the real one. Python has none after ``<&-``.
    stdin = None if piped is None else io.StringIO(piped)
    monkeypatch.setattr("sys.stdin", stdin)

    with pytest.raises(SystemExit) as excinfo:
        cli([command, str(target), "--file", str(config_file)])

    assert excinfo.value.code == 1
    assert capsys.readouterr().err == (
        "vcspull: cannot ask for confirmation, because standard input is not a "
        "terminal; use --yes to skip the question\n"
    )
    if stdin is not None:
        assert stdin.read() == piped
    assert not config_file.exists()


def test_refused_choice_of_a_workspace_root_names_the_option(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``echo 2 | vcspull add`` chose a root, which ``--yes`` alone does not."""
    config = "~/code/:\n  a: git+https://a.example/a.git\n~/work/: {}\n"
    config_file = write_config(tmp_path / "repos.yaml", config)
    # Replace stdin: pytest closes the real one.
    monkeypatch.setattr("sys.stdin", io.StringIO("2\n"))

    with pytest.raises(SystemExit) as excinfo:
        cli(["add", "https://a.example/flask.git", "--file", str(config_file)])

    assert excinfo.value.code == 1
    assert capsys.readouterr().err.endswith(
        "; use --yes to skip the question, and --workspace to choose a workspace root\n"
    )
    assert config_file.read_text(encoding="utf-8") == config


def test_sync_checks_out_into_a_path_in_the_home_directory(
    tmp_path: pathlib.Path,
    user_path: pathlib.Path,
    create_git_remote_repo: CreateRepoFn,
) -> None:
    """``path: ~/src/hello`` is a checkout at home, not a folder named ``~``."""
    remote = create_git_remote_repo(
        remote_repo_post_init=git_remote_repo_single_commit_post_init
    )
    config_file = write_config(
        tmp_path / "repos.yaml",
        f"~/code/:\n  hello:\n    repo: git+file://{remote}\n    path: ~/src/hello\n",
    )

    with contextlib.suppress(SystemExit):
        cli(["sync", "--all", "--exit-on-error", "--file", str(config_file)])

    assert not (pathlib.Path.cwd() / "~").exists()
    assert (user_path / "src" / "hello" / "testfile.test").is_file()
