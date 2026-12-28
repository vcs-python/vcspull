"""Tests for vcspull status command."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
import typing as t

import pytest
import yaml
from libvcs.sync.git import GitSync
from libvcs.sync.hg import HgSync

from vcspull.cli import cli
from vcspull.cli._output import PlanAction
from vcspull.cli.status import (
    _run_git_command,
    check_repo_status,
    map_in_threads,
    status_repos,
)
from vcspull.cli.sync import SyncPlanConfig, _build_plan_entry

if t.TYPE_CHECKING:
    import pathlib

    from _pytest.monkeypatch import MonkeyPatch
    from libvcs.sync.svn import SvnSync

    from vcspull.types import ConfigDict


def test_status_reports_native_mercurial_state(
    hg_repo: HgSync, monkeypatch: MonkeyPatch
) -> None:
    """Mercurial status retains native identity, local dirt, and resolved drift."""
    revision = hg_repo.get_position().revision
    (hg_repo.path / "unknown").write_text("local\n")
    repo: t.Any = {
        "name": "project",
        "path": str(hg_repo.path),
        "url": hg_repo.url,
        "vcs": "hg",
        "working_copy": {"rev": revision},
    }

    def forbidden(*args: t.Any, **kwargs: t.Any) -> t.NoReturn:
        msg = "status attempted Mercurial mutation"
        raise AssertionError(msg)

    # Reading position and dirt must not invoke either network or update entry point.
    monkeypatch.setattr(HgSync, "update_repo", forbidden)
    monkeypatch.setattr(type(hg_repo.cmd), "pull", forbidden)
    status = check_repo_status(repo)
    assert status["vcs"] == "hg"
    assert status["clean"] is False
    assert status["position"] is not None
    assert status["position"]["ref_kind"] == "branch"
    assert status["position"]["revision"] == revision
    assert status["drifted"] is False
    assert status["errors"] == []
    (hg_repo.path / "unknown").unlink()
    # A clone stores file:// as a plain path; sync writes the configured URL.
    hg_repo.set_remotes(overwrite=True)
    plan = _build_plan_entry(repo, config=SyncPlanConfig(fetch=False, offline=True))
    assert plan.action is PlanAction.UNCHANGED
    repo.pop("working_copy")
    plan = _build_plan_entry(repo, config=SyncPlanConfig(fetch=False, offline=True))
    assert plan.action is PlanAction.UNCHANGED


@pytest.mark.parametrize("target", ["current", "HEAD"])
def test_status_reports_native_subversion_state(
    svn_repo: SvnSync, target: str, monkeypatch: MonkeyPatch
) -> None:
    """SVN reports local dirt and revision; remote HEAD remains unavailable."""
    from libvcs._internal import svn_preservation

    revision = svn_repo.get_position().revision
    (svn_repo.path / "unknown").write_text("local\n")
    repo: t.Any = {
        "name": "project",
        "path": str(svn_repo.path),
        "url": svn_repo.url,
        "vcs": "svn",
        "working_copy": {"rev": revision if target == "current" else target},
    }
    native = svn_preservation.WorkingCopy.xml

    def local_read(working_copy: t.Any, arguments: list[str], **kwargs: t.Any) -> t.Any:
        assert arguments[0] in {"info", "status", "proplist"}
        assert "--show-updates" not in arguments
        assert arguments[-1] == "."
        return native(working_copy, arguments, **kwargs)

    monkeypatch.setattr(svn_preservation.WorkingCopy, "xml", local_read)
    status = check_repo_status(repo)
    assert status["vcs"] == "svn"
    assert status["clean"] is False
    assert status["position"] is not None
    assert status["position"]["ref_kind"] == "url"
    assert status["position"]["revision"] == revision
    assert status["drifted"] is (False if target == "current" else None)
    assert status["errors"] == []
    (svn_repo.path / "unknown").unlink()
    plan = _build_plan_entry(repo, config=SyncPlanConfig(fetch=False, offline=True))
    assert plan.action is (
        PlanAction.UNCHANGED if target == "current" else PlanAction.UPDATE
    )
    if target == "HEAD":
        assert plan.detail == f"r{revision}; server not checked"


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("uniform", False),
        ("mixed", None),
        ("switched", True),
        ("url", True),
        ("revision", True),
    ],
)
def test_status_compares_subversion_native_facts(
    tmp_path: pathlib.Path, monkeypatch: MonkeyPatch, case: str, expected: bool | None
) -> None:
    """Matching root revisions alone cannot establish a mixed or switched match."""
    import types

    from libvcs.sync.base import WorkingCopyPosition

    (tmp_path / ".svn").mkdir()
    position = WorkingCopyPosition(
        "2" if case == "revision" else "1",
        "file:///different" if case == "url" else "file:///repository",
        "url",
        follows=False,
        mixed=case == "mixed",
        switched=case == "switched",
    )
    project = types.SimpleNamespace(
        is_dirty=lambda: False,
        get_position=lambda: position,
        resolve_target=lambda target: WorkingCopyPosition(
            "1", "file:///repository", "url", follows=False
        ),
    )
    monkeypatch.setattr(
        "vcspull.cli.status.create_sync_project", lambda *a, **kw: project
    )
    monkeypatch.setattr("vcspull.cli.status.remote_changes", lambda repo: [])
    repo: t.Any = {
        "name": "project",
        "path": tmp_path,
        "vcs": "svn",
        "working_copy": {"rev": 1},
    }
    status = check_repo_status(repo)
    assert status["drifted"] is expected
    assert bool(status["errors"]) is (case == "mixed")


def test_status_dirty_failure_remains_unknown(
    tmp_path: pathlib.Path, monkeypatch: MonkeyPatch
) -> None:
    """A failed native dirty probe cannot report clean or matched state."""
    import types

    (tmp_path / ".git").mkdir()

    def unavailable() -> t.NoReturn:
        message = "native status unavailable"
        raise OSError(message)

    project = types.SimpleNamespace(is_dirty=unavailable)
    monkeypatch.setattr(
        "vcspull.cli.status.create_sync_project", lambda *a, **kw: project
    )
    repo: t.Any = {"name": "project", "path": tmp_path, "vcs": "git"}
    status = check_repo_status(repo)
    assert status["clean"] is None
    assert status["drifted"] is None
    assert status["errors"] == [
        {"step": "dirty", "message": "native status unavailable"}
    ]


def test_detailed_status_disables_git_lazy_fetch(monkeypatch: MonkeyPatch) -> None:
    """Supplemental history reads cannot fetch missing promisor objects."""
    import pathlib

    calls = []

    def capture(args: list[str], **kwargs: t.Any) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, "0 0\n", "")

    # Check the subprocess boundary, including implicit Git object acquisition.
    monkeypatch.setattr("vcspull.cli.status.subprocess.run", capture)
    _run_git_command(pathlib.Path(), "rev-list", "--count", "HEAD")
    args, kwargs = calls[0]
    assert args[:3] == ["git", "-c", "protocol.allow=never"]
    assert kwargs["env"]["GIT_NO_LAZY_FETCH"] == "1"
    assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"


@pytest.mark.parametrize("selector", ["tag", "commit", "implicit"])
def test_plan_accounts_for_git_attachment(git_repo: GitSync, selector: str) -> None:
    """Following a fixed target detaches; an implicit detached target stays put."""
    revision = git_repo.get_revision()
    git_repo.run(["tag", "alias"])
    repo: t.Any = {
        "name": "project",
        "path": str(git_repo.path),
        "url": git_repo.url,
        "vcs": "git",
    }
    if selector == "implicit":
        git_repo.run(["checkout", "--detach", revision])
    else:
        repo["working_copy"] = {selector: "alias" if selector == "tag" else revision}
    status = check_repo_status(repo)
    assert status["drifted"] is False
    plan = _build_plan_entry(repo, config=SyncPlanConfig(fetch=False, offline=True))
    assert plan.action is (
        PlanAction.UNCHANGED if selector == "implicit" else PlanAction.UPDATE
    )


@pytest.mark.parametrize("explicit", [True, False])
def test_status_reports_configured_backend_mismatch(
    git_repo: GitSync, explicit: bool
) -> None:
    """A checkout for another VCS cannot establish the configured target's state."""
    repo: t.Any = {
        "name": "wrong-vcs",
        "path": str(git_repo.path),
        "url": "hg+https://example.com/project",
        "working_copy": {"rev": "tip"},
    }
    if explicit:
        repo["vcs"] = "hg"
    status = check_repo_status(repo)
    assert status["vcs"] == "git"
    assert status["drifted"] is None
    assert status["clean"] is None
    assert status["errors"][0]["step"] == "configuration"


@pytest.mark.parametrize("selector", ["branch", "tag", "commit", "unavailable"])
def test_status_resolves_target_without_fetching(
    git_repo: GitSync, selector: str, monkeypatch: MonkeyPatch
) -> None:
    """Aliases match by object ID; unavailable refs stay unknown without fetching."""
    git_repo.run(["branch", "alias"])
    git_repo.run(["tag", "alias"])
    revision = git_repo.get_revision()
    key = "branch" if selector == "unavailable" else selector
    value = (
        "absent"
        if selector == "unavailable"
        else (revision if selector == "commit" else "alias")
    )
    repo: t.Any = {
        "name": "project",
        "path": str(git_repo.path),
        "url": git_repo.url,
        "vcs": "git",
        "working_copy": {key: value, "sync": {"drift": "warn"}},
    }

    # A status request must never contact a remote or execute an update.
    def forbidden(*args: t.Any, **kwargs: t.Any) -> t.NoReturn:
        msg = "status attempted mutation"
        raise AssertionError(msg)

    monkeypatch.setattr(GitSync, "update_repo", forbidden)
    monkeypatch.setattr(type(git_repo.cmd), "fetch", forbidden)
    status = check_repo_status(repo)
    assert status["position"] is not None
    assert status["policy"] is not None
    assert status["position"]["revision"] == revision
    assert status["policy"]["drift"] == "warn"
    assert status["drifted"] is (None if selector == "unavailable" else False)
    if selector == "unavailable":
        assert status["errors"][0]["step"] == "target"
    else:
        git_repo.run(["commit", "--allow-empty", "-m", "advance"])
        assert check_repo_status(repo)["drifted"] is True
    plan = _build_plan_entry(repo, config=SyncPlanConfig(fetch=False, offline=True))
    assert plan.action is (
        PlanAction.ERROR if selector == "unavailable" else PlanAction.UNCHANGED
    )


ConfigData: t.TypeAlias = dict[str, dict[str, dict[str, str]]]


def create_test_config(config_path: pathlib.Path, repos: ConfigData) -> None:
    """Create a test config file."""
    with config_path.open("w", encoding="utf-8") as f:
        yaml.dump(repos, f)


def init_git_repo(repo_path: pathlib.Path) -> None:
    """Initialize a git repository."""
    repo_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True)


def git(repo_path: pathlib.Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Run a git command in the provided repository."""
    return subprocess.run(
        ["git", *args],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )


def configure_git_identity(repo_path: pathlib.Path) -> None:
    """Configure Git author information for disposable repositories."""
    git(repo_path, "config", "user.email", "ci@example.com")
    git(repo_path, "config", "user.name", "vcspull-tests")


def commit_file(
    repo_path: pathlib.Path,
    filename: str,
    content: str,
    message: str,
) -> None:
    """Create a file, add it, and commit."""
    file_path = repo_path / filename
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content)
    git(repo_path, "add", filename)
    git(repo_path, "commit", "-m", message)


def setup_repo_with_remote(
    base_path: pathlib.Path,
) -> tuple[pathlib.Path, pathlib.Path]:
    """Create a repository with a bare remote and an initial commit."""
    remote_path = base_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", str(remote_path)],
        check=True,
        capture_output=True,
    )

    repo_path = base_path / "workspace" / "project"
    repo_path.mkdir(parents=True, exist_ok=True)
    git(repo_path, "init")
    configure_git_identity(repo_path)
    commit_file(repo_path, "README.md", "initial", "feat: initial commit")
    git(repo_path, "branch", "-M", "main")
    git(repo_path, "remote", "add", "origin", str(remote_path))
    git(repo_path, "push", "-u", "origin", "main")

    return repo_path, remote_path


class CheckRepoStatusFixture(t.NamedTuple):
    """Fixture for check_repo_status test cases."""

    test_id: str
    create_repo: bool
    create_git: bool
    expected_exists: bool
    expected_is_git: bool


CHECK_REPO_STATUS_FIXTURES: list[CheckRepoStatusFixture] = [
    CheckRepoStatusFixture(
        test_id="repo-exists-with-git",
        create_repo=True,
        create_git=True,
        expected_exists=True,
        expected_is_git=True,
    ),
    CheckRepoStatusFixture(
        test_id="repo-exists-no-git",
        create_repo=True,
        create_git=False,
        expected_exists=True,
        expected_is_git=False,
    ),
    CheckRepoStatusFixture(
        test_id="repo-missing",
        create_repo=False,
        create_git=False,
        expected_exists=False,
        expected_is_git=False,
    ),
]


class StatusRunFixture(t.NamedTuple):
    """Fixture for end-to-end status command runs."""

    test_id: str
    workspace_filter: str | None
    output_ndjson: bool
    expected_names: list[str]


STATUS_RUN_FIXTURES: list[StatusRunFixture] = [
    StatusRunFixture(
        test_id="workspace-filter",
        workspace_filter="~/code/",
        output_ndjson=False,
        expected_names=["repo1"],
    ),
    StatusRunFixture(
        test_id="ndjson-output",
        workspace_filter=None,
        output_ndjson=True,
        expected_names=["repo1"],
    ),
]


class StatusDetailedFixture(t.NamedTuple):
    """Fixture for detailed status scenarios."""

    test_id: str
    make_dirty: bool
    local_ahead: bool
    local_behind: bool
    expected_clean: bool
    expected_ahead: int
    expected_behind: int


STATUS_DETAILED_FIXTURES: list[StatusDetailedFixture] = [
    StatusDetailedFixture(
        test_id="clean-in-sync",
        make_dirty=False,
        local_ahead=False,
        local_behind=False,
        expected_clean=True,
        expected_ahead=0,
        expected_behind=0,
    ),
    StatusDetailedFixture(
        test_id="dirty-working-tree",
        make_dirty=True,
        local_ahead=False,
        local_behind=False,
        expected_clean=False,
        expected_ahead=0,
        expected_behind=0,
    ),
    StatusDetailedFixture(
        test_id="ahead-of-remote",
        make_dirty=False,
        local_ahead=True,
        local_behind=False,
        expected_clean=True,
        expected_ahead=1,
        expected_behind=0,
    ),
    StatusDetailedFixture(
        test_id="behind-remote",
        make_dirty=False,
        local_ahead=False,
        local_behind=True,
        expected_clean=True,
        expected_ahead=0,
        expected_behind=1,
    ),
]


@pytest.mark.parametrize(
    list(CheckRepoStatusFixture._fields),
    CHECK_REPO_STATUS_FIXTURES,
    ids=[fixture.test_id for fixture in CHECK_REPO_STATUS_FIXTURES],
)
def test_check_repo_status(
    test_id: str,
    create_repo: bool,
    create_git: bool,
    expected_exists: bool,
    expected_is_git: bool,
    tmp_path: pathlib.Path,
) -> None:
    """Test checking individual repository status."""
    repo_path = tmp_path / "test-repo"

    if create_repo:
        if create_git:
            init_git_repo(repo_path)
        else:
            (repo_path / "not-a-checkout").mkdir(parents=True)

    repo_dict = t.cast(
        "ConfigDict",
        {
            "vcs": None,
            "name": "test-repo",
            "path": repo_path,
            "url": str(repo_path),
            "workspace_root": str(tmp_path),
        },
    )

    status = check_repo_status(repo_dict, detailed=False)

    assert status["exists"] == expected_exists
    assert status["is_git"] == expected_is_git
    assert status["name"] == "test-repo"


def test_status_repos_all(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test checking status of all repositories."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    # Create config with repos
    config_file = tmp_path / ".vcspull.yaml"
    repo1_path = tmp_path / "code" / "repo1"

    config_data = {
        str(tmp_path / "code") + "/": {
            "repo1": {"repo": "git+https://github.com/user/repo1.git"},
            "repo2": {"repo": "git+https://github.com/user/repo2.git"},
        },
    }
    create_test_config(config_file, config_data)

    # Create one repo, leave other missing
    init_git_repo(repo1_path)

    # Run status
    status_repos(
        repo_patterns=[],
        config_path=config_file,
        workspace_root=None,
        detailed=False,
        output_json=False,
        output_ndjson=False,
        color="never",
    )

    captured = capsys.readouterr()

    # Should mention repo1 exists
    assert "repo1" in captured.out
    # Should mention repo2 is missing
    assert "repo2" in captured.out
    assert "missing" in captured.out.lower()
    # Should have summary
    assert "Summary" in captured.out


def test_status_repos_json_output(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test status output in JSON format."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    repo_path = tmp_path / "code" / "myrepo"

    config_data = {
        str(tmp_path / "code") + "/": {
            "myrepo": {"repo": "git+https://github.com/user/myrepo.git"},
        },
    }
    create_test_config(config_file, config_data)

    # Create the repo
    init_git_repo(repo_path)

    # Run status with JSON output
    status_repos(
        repo_patterns=[],
        config_path=config_file,
        workspace_root=None,
        detailed=False,
        output_json=True,
        output_ndjson=False,
        color="never",
    )

    captured = capsys.readouterr()

    # Parse JSON output
    output_data = json.loads(captured.out)
    assert isinstance(output_data, list)

    # Find status and summary entries
    status_entries = [item for item in output_data if item.get("reason") == "status"]
    summary_entries = [item for item in output_data if item.get("reason") == "summary"]

    assert len(status_entries) > 0
    assert len(summary_entries) == 1

    # Check status entry
    repo_status = status_entries[0]
    assert repo_status["name"] == "myrepo"
    assert repo_status["exists"] is True
    assert repo_status["is_git"] is True


def test_status_repos_detailed(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test detailed status output."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    repo_path, remote_path = setup_repo_with_remote(tmp_path)

    config_data = {
        str(repo_path.parent) + "/": {
            "project": {"repo": f"git+file://{remote_path}"},
        },
    }
    create_test_config(config_file, config_data)

    # Run status with detailed mode
    status_repos(
        repo_patterns=[],
        config_path=config_file,
        workspace_root=None,
        detailed=True,
        output_json=False,
        output_ndjson=False,
        color="never",
    )

    captured = capsys.readouterr()

    # Should show path and branch details in detailed mode
    assert "Path:" in captured.out or str(repo_path) in captured.out
    assert "Branch:" in captured.out
    assert "Ahead/Behind:" in captured.out


def test_status_repos_pattern_filter(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test status with pattern filtering."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"

    config_data = {
        str(tmp_path / "code") + "/": {
            "flask": {"repo": "git+https://github.com/pallets/flask.git"},
            "django": {"repo": "git+https://github.com/django/django.git"},
        },
    }
    create_test_config(config_file, config_data)

    # Run status with pattern
    status_repos(
        repo_patterns=["fla*"],
        config_path=config_file,
        workspace_root=None,
        detailed=False,
        output_json=False,
        output_ndjson=False,
        color="never",
    )

    captured = capsys.readouterr()

    # Should only show flask
    assert "flask" in captured.out
    assert "django" not in captured.out


@pytest.mark.parametrize(
    list(StatusRunFixture._fields),
    STATUS_RUN_FIXTURES,
    ids=[fixture.test_id for fixture in STATUS_RUN_FIXTURES],
)
def test_status_repos_workspace_filter_and_ndjson(
    test_id: str,
    workspace_filter: str | None,
    output_ndjson: bool,
    expected_names: list[str],
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test status workspace filtering and NDJSON output."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    repo_path = tmp_path / "code" / "repo1"
    other_repo_path = tmp_path / "work" / "repo2"

    config_data = {
        str(tmp_path / "code") + "/": {
            "repo1": {"repo": "git+https://github.com/user/repo1.git"},
        },
        str(tmp_path / "work") + "/": {
            "repo2": {"repo": "git+https://github.com/user/repo2.git"},
        },
    }
    create_test_config(config_file, config_data)

    init_git_repo(repo_path)
    init_git_repo(other_repo_path)

    status_repos(
        repo_patterns=[],
        config_path=config_file,
        workspace_root=workspace_filter,
        detailed=False,
        output_json=False,
        output_ndjson=output_ndjson,
        color="never",
    )

    captured = capsys.readouterr()

    if output_ndjson:
        status_entries = []
        for line in captured.out.splitlines():
            line = line.strip()
            if not line:
                continue
            payload = json.loads(line)
            if payload.get("reason") == "status":
                status_entries.append(payload)
        names = [entry["name"] for entry in status_entries]
        for expected in expected_names:
            assert expected in names
    else:
        for expected in expected_names:
            assert expected in captured.out
        # Ensure other repo is not shown when filtered
        if workspace_filter:
            assert "repo2" not in captured.out


@pytest.mark.parametrize(
    list(StatusDetailedFixture._fields),
    STATUS_DETAILED_FIXTURES,
    ids=[fixture.test_id for fixture in STATUS_DETAILED_FIXTURES],
)
def test_status_repos_detailed_metrics(
    test_id: str,
    make_dirty: bool,
    local_ahead: bool,
    local_behind: bool,
    expected_clean: bool,
    expected_ahead: int,
    expected_behind: int,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Detailed output includes branch and ahead/behind counters."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    repo_path, remote_path = setup_repo_with_remote(tmp_path)

    if make_dirty:
        dirty_file = repo_path / f"dirty-{test_id}.txt"
        dirty_file.write_text("dirty worktree")

    if local_ahead:
        commit_file(
            repo_path,
            f"ahead-{test_id}.txt",
            "ahead",
            f"feat: ahead commit for {test_id}",
        )

    if local_behind:
        other_clone = tmp_path / "other"
        subprocess.run(
            ["git", "clone", str(remote_path), str(other_clone)],
            check=True,
            capture_output=True,
        )
        git(other_clone, "checkout", "-B", "main", "origin/main")
        configure_git_identity(other_clone)
        commit_file(
            other_clone,
            f"remote-{test_id}.txt",
            "remote",
            f"feat: remote commit for {test_id}",
        )
        git(other_clone, "push", "origin", "main")
        git(repo_path, "fetch", "origin")

    config_file = tmp_path / ".vcspull.yaml"
    config_data = {
        str(repo_path.parent) + "/": {
            "project": {"repo": f"git+file://{remote_path}"},
        },
    }
    create_test_config(config_file, config_data)

    status_repos(
        repo_patterns=[],
        config_path=config_file,
        workspace_root=None,
        detailed=True,
        output_json=True,
        output_ndjson=False,
        color="never",
    )

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    status_entries = [entry for entry in payload if entry.get("reason") == "status"]
    assert len(status_entries) == 1

    entry = status_entries[0]
    assert entry["name"] == "project"
    assert entry["branch"] == "main"
    assert entry["clean"] == expected_clean
    assert entry["ahead"] == expected_ahead
    assert entry["behind"] == expected_behind


def test_status_names_an_unfinished_command(
    git_repo: GitSync, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """It showed ✓ for a checkout that ``sync`` refuses to touch."""
    config = tmp_path / "repos.yaml"
    write = {str(git_repo.path.parent): {git_repo.path.name: f"git+{git_repo.url}"}}
    config.write_text(yaml.safe_dump(write), encoding="utf-8")
    (git_repo.path / ".git" / "rebase-merge").mkdir()

    cli(["status", "--file", str(config)])

    expected = f"⚠ {git_repo.path.name}: up to date; rebase in progress"
    assert expected in capsys.readouterr().out


@pytest.mark.parametrize(
    "command",
    [
        ["status"],
        ["sync", "--all", "--dry-run", "--offline"],
        ["worktree", "list"],
        ["worktree", "sync", "--dry-run", "*"],
    ],
    ids=" ".join,
)
def test_reading_a_checkout_does_not_lock_it(
    command: list[str], tmp_path: pathlib.Path, monkeypatch: MonkeyPatch
) -> None:
    """Git would lock and rewrite the index, and a second dry run would stop at that."""
    remote = tmp_path / "remote"
    init_git_repo(remote)
    configure_git_identity(remote)
    commit_file(remote, "file", "text", "Add file")
    git(remote, "tag", "v1")
    checkout, worktree = tmp_path / "code" / "app", tmp_path / "app-v1"
    git(tmp_path, "clone", str(remote), str(checkout))
    git(checkout, "worktree", "add", str(worktree), "v1")
    config_file = tmp_path / "repos.yaml"
    config_file.write_text(
        f"{tmp_path}/code/:\n"
        "  app:\n"
        f"    repo: git+file://{remote}\n"
        "    worktrees:\n"
        f"      - {{dir: {worktree}, tag: v1}}\n",
        encoding="utf-8",
    )
    indexes = [checkout / ".git/index", checkout / ".git/worktrees/app-v1/index"]
    # A file with another time than the index says makes Git refresh the index.
    for folder in (checkout, worktree):
        os.utime(folder / "file", (1_000_000_000, 1_000_000_000))
    before = [index.read_bytes() for index in indexes]

    cli([*command, "--file", str(config_file)])

    assert [index.read_bytes() for index in indexes] == before
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "1")
    git(checkout, "status")
    git(worktree, "status")
    assert all(
        index.read_bytes() != old for index, old in zip(indexes, before, strict=True)
    ), "git had nothing to refresh, so this test proves nothing"


def test_map_in_threads_stops_what_a_stopped_check_starts_next() -> None:
    """The ``git`` that ran next went on after vcspull had ended."""
    commands: list[subprocess.Popen[bytes]] = []

    def check(_repo: object) -> str:
        for _ in range(3):
            commands.append(subprocess.Popen(["sleep", "30"]))
            commands[-1].wait()
        return "done"

    repo: t.Any = {"name": "hung"}
    try:
        map_in_threads(
            check,
            [repo],
            limit=1,
            timeout=0.1,
            on_result=lambda _: None,
            on_failure=lambda _repo, error: str(error),
        )
        assert [command.returncode for command in commands] == [-signal.SIGKILL] * 3
    finally:
        for command in commands:
            command.kill()


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal masks")
def test_map_in_threads_notices_a_signal_that_does_not_wake_it() -> None:
    """A signal just before the wait began was noticed only at the time limit.

    One that another thread receives leaves the main thread in the same state.
    """
    over = threading.Event()

    def interrupt() -> None:
        time.sleep(0.2)
        os.kill(os.getpid(), signal.SIGINT)

    def check(_repo: object) -> str:
        over.wait(20)
        return "done"

    repo: t.Any = {"name": "flask"}
    receiver = threading.Thread(target=interrupt)
    receiver.start()
    blocked = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
    began = time.monotonic()
    try:
        with pytest.raises(KeyboardInterrupt):
            map_in_threads(
                check,
                [repo],
                limit=1,
                timeout=20,
                on_result=lambda _: None,
                on_failure=lambda _, error: str(error),
            )
    finally:
        over.set()
        receiver.join()
        signal.pthread_sigmask(signal.SIG_SETMASK, blocked)
    assert time.monotonic() - began < 10


def test_map_in_threads_keeps_order_and_limit() -> None:
    """Results follow the config, and no more than ``limit`` checks overlap."""
    repos = t.cast("list[ConfigDict]", [{"name": f"repo{i}"} for i in range(10)])
    lock = threading.Lock()
    running = 0
    peak = 0

    def check(repo: ConfigDict) -> str:
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.02 if repo["name"] == "repo0" else 0.005)
        with lock:
            running -= 1
        return repo["name"]

    seen: list[str] = []
    results = map_in_threads(
        check,
        repos,
        limit=3,
        timeout=5,
        on_result=seen.append,
        on_failure=lambda repo, error: str(error),
    )

    assert results == [repo["name"] for repo in repos]
    assert sorted(seen) == sorted(results)
    assert peak == 3


def test_map_in_threads_survives_an_unexpected_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A parse error in one repository, or a system without ``ps``, lost every row."""
    repos = t.cast("list[ConfigDict]", [{"name": n} for n in ("one", "bad", "hung")])
    release = threading.Event()
    monkeypatch.setenv("PATH", str(tmp_path))

    def check(repo: ConfigDict) -> str:
        if repo["name"] == "bad":
            message = "not well-formed"
            raise SyntaxError(message)
        if repo["name"] == "hung":
            release.wait()
        return repo["name"]

    results = map_in_threads(
        check,
        repos,
        limit=3,
        timeout=0.2,
        on_result=lambda result: None,
        on_failure=lambda repo, error: str(error),
    )
    release.set()

    assert results == ["one", "not well-formed", "no answer within 0.2 seconds"]


def test_status_repos_concurrent_mode(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test status_repos with concurrent mode enabled."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    repo1_path = tmp_path / "code" / "repo1"
    repo2_path = tmp_path / "code" / "repo2"

    config_data = {
        str(tmp_path / "code") + "/": {
            "repo1": {"repo": "git+https://github.com/user/repo1.git"},
            "repo2": {"repo": "git+https://github.com/user/repo2.git"},
        },
    }
    create_test_config(config_file, config_data)

    init_git_repo(repo1_path)
    init_git_repo(repo2_path)

    # Run with concurrent mode
    status_repos(
        repo_patterns=[],
        config_path=config_file,
        workspace_root=None,
        detailed=False,
        output_json=False,
        output_ndjson=False,
        color="never",
        concurrent=True,
        max_concurrent=None,
    )

    captured = capsys.readouterr()
    assert "repo1" in captured.out
    assert "repo2" in captured.out
    assert "Summary" in captured.out


def test_status_repos_sequential_mode(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test status_repos with sequential mode (no concurrency)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    repo_path = tmp_path / "code" / "repo1"

    config_data = {
        str(tmp_path / "code") + "/": {
            "repo1": {"repo": "git+https://github.com/user/repo1.git"},
        },
    }
    create_test_config(config_file, config_data)

    init_git_repo(repo_path)

    # Run with sequential mode
    status_repos(
        repo_patterns=[],
        config_path=config_file,
        workspace_root=None,
        detailed=False,
        output_json=False,
        output_ndjson=False,
        color="never",
        concurrent=False,
        max_concurrent=None,
    )

    captured = capsys.readouterr()
    assert "repo1" in captured.out
    assert "Summary" in captured.out


def test_status_repos_concurrent_json_output(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test that concurrent mode produces correct JSON output."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    repo1_path = tmp_path / "code" / "repo1"

    config_data = {
        str(tmp_path / "code") + "/": {
            "repo1": {"repo": "git+https://github.com/user/repo1.git"},
            "repo2": {"repo": "git+https://github.com/user/repo2.git"},
        },
    }
    create_test_config(config_file, config_data)

    init_git_repo(repo1_path)
    # Leave repo2 missing (not initialized)

    status_repos(
        repo_patterns=[],
        config_path=config_file,
        workspace_root=None,
        detailed=False,
        output_json=True,
        output_ndjson=False,
        color="never",
        concurrent=True,
        max_concurrent=5,
    )

    captured = capsys.readouterr()
    output_data = json.loads(captured.out)

    status_entries = [item for item in output_data if item.get("reason") == "status"]
    summary_entries = [item for item in output_data if item.get("reason") == "summary"]

    assert len(status_entries) == 2
    assert len(summary_entries) == 1

    # Check summary
    summary = summary_entries[0]
    assert summary["total"] == 2
    assert summary["exists"] == 1
    assert summary["missing"] == 1
    assert "duration_ms" in summary  # Should have timing when concurrent


def test_status_repos_concurrent_max_concurrent_limit(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test that max_concurrent parameter is respected."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    repos_data = {}

    # Create multiple repos
    for i in range(5):
        repo_path = tmp_path / "code" / f"repo{i}"
        init_git_repo(repo_path)
        repos_data[f"repo{i}"] = {"repo": f"git+https://github.com/user/repo{i}.git"}

    config_data = {str(tmp_path / "code") + "/": repos_data}
    create_test_config(config_file, config_data)

    # Run with max_concurrent=2
    status_repos(
        repo_patterns=[],
        config_path=config_file,
        workspace_root=None,
        detailed=False,
        output_json=True,
        output_ndjson=False,
        color="never",
        concurrent=True,
        max_concurrent=2,
    )

    captured = capsys.readouterr()
    output_data = json.loads(captured.out)

    status_entries = [item for item in output_data if item.get("reason") == "status"]
    assert len(status_entries) == 5  # All repos should be checked


# Tests for path contraction in JSON output


class StatusPathContractionFixture(t.NamedTuple):
    """Fixture for testing path contraction in status JSON/NDJSON output."""

    test_id: str
    output_json: bool
    output_ndjson: bool
    detailed: bool


STATUS_PATH_CONTRACTION_FIXTURES: list[StatusPathContractionFixture] = [
    StatusPathContractionFixture(
        test_id="json-output-contracts-paths",
        output_json=True,
        output_ndjson=False,
        detailed=False,
    ),
    StatusPathContractionFixture(
        test_id="ndjson-output-contracts-paths",
        output_json=False,
        output_ndjson=True,
        detailed=False,
    ),
    StatusPathContractionFixture(
        test_id="json-detailed-contracts-paths",
        output_json=True,
        output_ndjson=False,
        detailed=True,
    ),
]


@pytest.mark.parametrize(
    list(StatusPathContractionFixture._fields),
    STATUS_PATH_CONTRACTION_FIXTURES,
    ids=[fixture.test_id for fixture in STATUS_PATH_CONTRACTION_FIXTURES],
)
def test_status_repos_path_contraction(
    test_id: str,
    output_json: bool,
    output_ndjson: bool,
    detailed: bool,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test that status JSON/NDJSON output contracts home directory paths."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    repo1_path = tmp_path / "code" / "repo1"
    repo2_path = tmp_path / "code" / "repo2"

    config_data = {
        str(tmp_path / "code") + "/": {
            "repo1": {"repo": "git+https://github.com/user/repo1.git"},
            "repo2": {"repo": "git+https://github.com/user/repo2.git"},
        },
    }
    create_test_config(config_file, config_data)

    init_git_repo(repo1_path)
    init_git_repo(repo2_path)

    status_repos(
        repo_patterns=[],
        config_path=config_file,
        workspace_root=None,
        detailed=detailed,
        output_json=output_json,
        output_ndjson=output_ndjson,
        color="never",
        concurrent=False,  # Use sequential for deterministic testing
        max_concurrent=None,
    )

    captured = capsys.readouterr()

    if output_json:
        output_data = json.loads(captured.out)
        status_entries = [
            item for item in output_data if item.get("reason") == "status"
        ]
        for entry in status_entries:
            path = entry["path"]
            # Path should start with ~/ not /home/<user>/
            assert path.startswith("~/"), f"Path {path} should be contracted to ~/..."
            assert not path.startswith(str(tmp_path)), (
                f"Path {path} should not contain absolute home path"
            )
    elif output_ndjson:
        lines = [line for line in captured.out.strip().split("\n") if line]
        status_entries = [
            json.loads(line)
            for line in lines
            if json.loads(line).get("reason") == "status"
        ]
        for entry in status_entries:
            path = entry["path"]
            # Path should start with ~/ not /home/<user>/
            assert path.startswith("~/"), f"Path {path} should be contracted to ~/..."
            assert not path.startswith(str(tmp_path)), (
                f"Path {path} should not contain absolute home path"
            )


def test_empty_folder_is_a_missing_checkout(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A clone that failed leaves one, and ``sync`` clones into it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "code" / "flask").mkdir(parents=True)
    url = "git+https://github.com/pallets/flask.git"
    create_test_config(tmp_path / "repos.yaml", {"~/code/": {"flask": {"repo": url}}})

    cli(["status", "--file", str(tmp_path / "repos.yaml")])
    assert "✗ flask: missing\n" in capsys.readouterr().out


def test_status_repos_non_git_not_counted_as_dirty(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Non-git directories should not be counted as dirty."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    non_git_path = tmp_path / "code" / "plain-dir"
    (non_git_path / "not-a-checkout").mkdir(parents=True)

    config_data = {
        str(tmp_path / "code") + "/": {
            "plain-dir": {"repo": "git+https://github.com/user/plain-dir.git"},
        },
    }
    create_test_config(config_file, config_data)

    status_repos(
        repo_patterns=[],
        config_path=config_file,
        workspace_root=None,
        detailed=False,
        output_json=True,
        output_ndjson=False,
        color="never",
        concurrent=False,
    )

    captured = capsys.readouterr()
    output_data = json.loads(captured.out)

    summary_entries = [item for item in output_data if item.get("reason") == "summary"]
    assert len(summary_entries) == 1

    summary = summary_entries[0]
    assert summary["dirty"] == 0
    assert summary["clean"] == 0
    assert summary["exists"] == 1


def test_status_matches_alias_and_formats_human_and_json_rows(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: MonkeyPatch,
) -> None:
    """``status`` filters by alias/glob and emits ``alias`` in human and JSON rows."""
    monkeypatch.setenv("HOME", str(tmp_path))
    config_file = tmp_path / ".vcspull.yaml"
    config_data = {
        "~/work/libtmux/": {
            "docs": {
                "repo": "git+https://github.com/libtmux/docs.git",
                "alias": "libtmux-docs",
            },
        },
        "~/study/python/": {
            "docs": {
                "repo": "git+https://github.com/python/docs.git",
            },
        },
    }
    create_test_config(config_file, config_data)

    status_repos(
        repo_patterns=["libtmux-*"],
        config_path=config_file,
        workspace_root=None,
        detailed=False,
        output_json=False,
        output_ndjson=False,
        color="never",
        concurrent=False,
    )
    human_out = capsys.readouterr().out
    assert "✗ docs (alias libtmux-docs): missing" in human_out
    assert "Summary: 1 repositories" in human_out

    status_repos(
        repo_patterns=[],
        config_path=config_file,
        workspace_root=None,
        detailed=False,
        output_json=True,
        output_ndjson=False,
        color="never",
        concurrent=False,
    )
    payload = [
        row
        for row in json.loads(capsys.readouterr().out)
        if row.get("reason") == "status"
    ]
    by_path = {row["path"]: row for row in payload}
    assert by_path["~/work/libtmux/docs"]["name"] == "docs"
    assert by_path["~/work/libtmux/docs"]["alias"] == "libtmux-docs"
    assert by_path["~/study/python/docs"]["name"] == "docs"
    assert by_path["~/study/python/docs"]["alias"] is None


@pytest.mark.parametrize("value", ["0", "-3", "many"])
def test_max_concurrent_must_be_positive(
    value: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Zero used to wait forever, and a negative number to end in a traceback."""
    with pytest.raises(SystemExit) as error:
        cli(["status", "--max-concurrent", value])

    assert error.value.code == 2
    assert "argument --max-concurrent: must be a" in capsys.readouterr().err
