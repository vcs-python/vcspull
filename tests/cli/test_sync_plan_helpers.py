"""Tests for sync planner helper utilities."""

from __future__ import annotations

import collections.abc as cabc
import json
import os
import subprocess
import typing as t

import pytest
from libvcs.pytest_plugin import (
    hg_remote_repo_single_commit_post_init,
    skip_if_hg_missing,
)

from vcspull.cli import cli
from vcspull.cli._output import PlanAction
from vcspull.cli.sync import SyncPlanConfig, _determine_plan_action, _maybe_fetch, sync

if t.TYPE_CHECKING:
    import pathlib

    from libvcs.pytest_plugin import CreateRepoFn

    from vcspull.cli.status import StatusResult


StatusOverride: t.TypeAlias = dict[str, bool | int | None]
CompletedProcessArgs: t.TypeAlias = (
    str
    | bytes
    | os.PathLike[str]
    | os.PathLike[bytes]
    | cabc.Sequence[str | bytes | os.PathLike[str] | os.PathLike[bytes]]
)


def _build_status(overrides: StatusOverride) -> StatusResult:
    """Build a StatusResult with defaults for required keys."""
    base: dict[str, object] = {
        "name": "repo",
        "path": "/tmp/repo",
        "workspace_root": "/tmp",
        "exists": False,
        "is_git": False,
        "vcs": None,
        "position": None,
        "target_position": None,
        "configured_target": False,
        "policy": None,
        "drifted": None,
        "errors": [],
        "clean": None,
        "branch": None,
        "ahead": None,
        "behind": None,
    }
    base.update(overrides)
    return t.cast("StatusResult", base)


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


class DeterminePlanActionFixture(t.NamedTuple):
    """Fixture for _determine_plan_action outcomes."""

    test_id: str
    status: StatusOverride
    config: SyncPlanConfig
    expected_action: PlanAction
    expected_detail: str


DETERMINE_PLAN_ACTION_FIXTURES: list[DeterminePlanActionFixture] = [
    DeterminePlanActionFixture(
        test_id="missing-repo",
        status={"exists": False},
        config=SyncPlanConfig(fetch=False, offline=False),
        expected_action=PlanAction.CLONE,
        expected_detail="missing",
    ),
    DeterminePlanActionFixture(
        test_id="not-git",
        status={"exists": True, "is_git": False},
        config=SyncPlanConfig(fetch=True, offline=False),
        expected_action=PlanAction.UPDATE,
        expected_detail="non-git VCS (detailed plan not available)",
    ),
    DeterminePlanActionFixture(
        test_id="dirty-working-tree",
        status={"exists": True, "is_git": True, "clean": False},
        config=SyncPlanConfig(fetch=True, offline=False),
        expected_action=PlanAction.BLOCKED,
        expected_detail="working tree has local changes",
    ),
    DeterminePlanActionFixture(
        test_id="diverged",
        status={"exists": True, "is_git": True, "clean": True, "ahead": 2, "behind": 3},
        config=SyncPlanConfig(fetch=True, offline=False),
        expected_action=PlanAction.BLOCKED,
        expected_detail="diverged (ahead 2, behind 3)",
    ),
    DeterminePlanActionFixture(
        test_id="behind-remote",
        status={"exists": True, "is_git": True, "clean": True, "ahead": 0, "behind": 4},
        config=SyncPlanConfig(fetch=True, offline=False),
        expected_action=PlanAction.UPDATE,
        expected_detail="behind 4",
    ),
    DeterminePlanActionFixture(
        test_id="ahead-remote",
        status={"exists": True, "is_git": True, "clean": True, "ahead": 1, "behind": 0},
        config=SyncPlanConfig(fetch=True, offline=False),
        expected_action=PlanAction.BLOCKED,
        expected_detail="ahead by 1",
    ),
    DeterminePlanActionFixture(
        test_id="up-to-date",
        status={"exists": True, "is_git": True, "clean": True, "ahead": 0, "behind": 0},
        config=SyncPlanConfig(fetch=True, offline=False),
        expected_action=PlanAction.UNCHANGED,
        expected_detail="up to date",
    ),
    DeterminePlanActionFixture(
        test_id="offline-remote-unknown",
        status={
            "exists": True,
            "is_git": True,
            "clean": True,
            "ahead": None,
            "behind": None,
        },
        config=SyncPlanConfig(fetch=True, offline=True),
        expected_action=PlanAction.UPDATE,
        expected_detail="remote state unknown (offline)",
    ),
    DeterminePlanActionFixture(
        test_id="needs-fetch",
        status={
            "exists": True,
            "is_git": True,
            "clean": True,
            "ahead": None,
            "behind": None,
        },
        config=SyncPlanConfig(fetch=True, offline=False),
        expected_action=PlanAction.UPDATE,
        expected_detail="remote state unknown; use --fetch",
    ),
]


@pytest.mark.parametrize(
    list(DeterminePlanActionFixture._fields),
    DETERMINE_PLAN_ACTION_FIXTURES,
    ids=[fixture.test_id for fixture in DETERMINE_PLAN_ACTION_FIXTURES],
)
def test_determine_plan_action(
    test_id: str,
    status: StatusOverride,
    config: SyncPlanConfig,
    expected_action: PlanAction,
    expected_detail: str,
) -> None:
    """Verify _determine_plan_action handles edge cases."""
    action, detail = _determine_plan_action(
        _build_status(status),
        config=config,
    )
    assert action is expected_action
    assert detail == expected_detail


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


_KEEP = "{branch: main, sync: {drift: keep}}"
_WARN = "{branch: main, sync: {drift: warn}}"
_PRESERVE = "{branch: main, sync: {dirty: preserve}}"

REMOTE_CHANGE_FIXTURES = [
    RemoteChangeFixture(
        test_id="same-url",
        entry="{repo: 'git+OLD'}",
        prepare=[],
        preview=[],
        action="unchanged",
        detail="configured target matches",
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
        detail=(
            "change origin from file:///nonexistent to NEW; "
            "change push URL of origin from OLD to NEW"
        ),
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
        detail="add remote fork NEW; target unknown until fetched",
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
        test_id="stored-before-insteadof",
        entry="{repo: 'git+OLD'}",
        prepare=[["config", "url.ssh://mirror/.insteadOf", "file:///"]],
        preview=[],
        action="unchanged",
        detail="configured target matches",
        changes_remotes=False,
    ),
    RemoteChangeFixture(
        test_id="ahead",
        entry="{repo: 'git+NEW'}",
        prepare=[["commit", "--allow-empty", "--message", "local"]],
        preview=[],
        action="update",
        detail="change origin from OLD to NEW; ahead by 1",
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
        detail="policy leaves checkout unchanged",
        changes_remotes=False,
    ),
    RemoteChangeFixture(
        test_id="drift-warn",
        entry=f"{{repo: 'git+NEW', working_copy: {_WARN}}}",
        prepare=[],
        preview=[],
        action="unchanged",
        detail="policy leaves checkout unchanged",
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
        git(checkout, *args)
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
