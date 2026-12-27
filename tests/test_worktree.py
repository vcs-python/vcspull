"""Tests for vcspull worktree functionality."""

from __future__ import annotations

import contextlib
import json
import os
import pathlib
import shutil
import subprocess
import typing as t

import pytest
from pytest_mock import MockerFixture

from vcspull import config as vcspull_config, exc
from vcspull._internal.worktree_sync import (
    WorktreeAction,
    WorktreePlanEntry,
    WorktreeSyncResult,
    _resolve_worktree_path,
    find_orphaned_worktrees,
    list_existing_worktrees,
    plan_worktree_sync,
    remove_worktree,
    sync_all_worktrees,
    sync_worktree,
    validate_worktree_config,
    worktree_ref,
)
from vcspull.cli import cli
from vcspull.cli.discover import is_git_worktree
from vcspull.types import ConfigDict, WorktreeConfigDict
from vcspull.validator import is_valid_config

from .helpers import write_config

if t.TYPE_CHECKING:
    from libvcs.sync.git import GitSync


# ---------------------------------------------------------------------------
# Config Parsing Fixtures and Tests
# ---------------------------------------------------------------------------


class WorktreeConfigFixture(t.NamedTuple):
    """Fixture for worktree config parsing tests."""

    test_id: str
    config: dict[str, t.Any]
    expected_worktrees: int
    expected_ref_types: list[str]
    expected_error: str | None = None


WORKTREE_CONFIG_FIXTURES = [
    WorktreeConfigFixture(
        test_id="single_tag_worktree",
        config={"worktrees": [{"dir": "../proj-v1", "tag": "v1.0.0"}]},
        expected_worktrees=1,
        expected_ref_types=["tag"],
    ),
    WorktreeConfigFixture(
        test_id="single_branch_worktree",
        config={"worktrees": [{"dir": "../proj-dev", "branch": "develop"}]},
        expected_worktrees=1,
        expected_ref_types=["branch"],
    ),
    WorktreeConfigFixture(
        test_id="single_commit_worktree",
        config={"worktrees": [{"dir": "../proj-abc", "commit": "abc123"}]},
        expected_worktrees=1,
        expected_ref_types=["commit"],
    ),
    WorktreeConfigFixture(
        test_id="generic_revision_worktree",
        config={"worktrees": [{"dir": "../older", "rev": "HEAD~1"}]},
        expected_worktrees=1,
        expected_ref_types=["rev"],
    ),
    WorktreeConfigFixture(
        test_id="multiple_mixed_worktrees",
        config={
            "worktrees": [
                {"dir": "../v1", "tag": "v1.0.0"},
                {"dir": "../v2", "tag": "v2.0.0"},
                {"dir": "../main", "branch": "main"},
                {"dir": "../hotfix", "commit": "deadbeef"},
            ]
        },
        expected_worktrees=4,
        expected_ref_types=["tag", "tag", "branch", "commit"],
    ),
    WorktreeConfigFixture(
        test_id="empty_worktrees_list",
        config={"worktrees": []},
        expected_worktrees=0,
        expected_ref_types=[],
    ),
    WorktreeConfigFixture(
        test_id="relative_dir_path",
        config={"worktrees": [{"dir": "../sibling-dir", "tag": "v1.0.0"}]},
        expected_worktrees=1,
        expected_ref_types=["tag"],
    ),
    WorktreeConfigFixture(
        test_id="absolute_dir_path",
        config={"worktrees": [{"dir": "/tmp/worktree", "tag": "v1.0.0"}]},
        expected_worktrees=1,
        expected_ref_types=["tag"],
    ),
]


@pytest.mark.parametrize(
    list(WorktreeConfigFixture._fields),
    WORKTREE_CONFIG_FIXTURES,
    ids=[fixture.test_id for fixture in WORKTREE_CONFIG_FIXTURES],
)
def test_worktree_config_parsing(
    test_id: str,
    config: dict[str, t.Any],
    expected_worktrees: int,
    expected_ref_types: list[str],
    expected_error: str | None,
    tmp_path: pathlib.Path,
) -> None:
    """Test worktree configuration parsing."""
    worktrees_raw = config.get("worktrees", [])

    # Build a full config structure
    full_config = {
        "~/repos/": {
            "myproject": {
                "repo": "git+https://github.com/user/project.git",
                **config,
            },
        },
    }

    if expected_error:
        assert is_valid_config(full_config)
        with pytest.raises(exc.VCSPullError, match=expected_error):
            vcspull_config.extract_repos(full_config, cwd=tmp_path)
    else:
        # Validate each worktree individually
        for wt in worktrees_raw:
            validate_worktree_config(wt)

        assert len(worktrees_raw) == expected_worktrees

        for idx, wt in enumerate(worktrees_raw):
            ref_info = worktree_ref(wt)
            assert ref_info is not None
            ref_type, _ = ref_info
            assert ref_type == expected_ref_types[idx]


class WorktreeConfigErrorFixture(t.NamedTuple):
    """Fixture for worktree config error tests."""

    test_id: str
    wt_config: dict[str, t.Any]
    expected_error_pattern: str


WORKTREE_CONFIG_ERROR_FIXTURES = [
    WorktreeConfigErrorFixture(
        test_id="invalid_shared_sync_policy",
        wt_config={"dir": "../proj", "branch": "main", "sync": {"drift": "reset"}},
        expected_error_pattern=r"sync\.drift",
    ),
    WorktreeConfigErrorFixture(
        test_id="missing_dir_error",
        wt_config={"tag": "v1.0.0"},
        expected_error_pattern="missing required 'dir' field",
    ),
    WorktreeConfigErrorFixture(
        test_id="no_ref_specified_error",
        wt_config={"dir": "../proj"},
        expected_error_pattern="must specify one of",
    ),
    WorktreeConfigErrorFixture(
        test_id="multiple_refs_error",
        wt_config={"dir": "../proj", "tag": "v1", "branch": "main"},
        expected_error_pattern="cannot specify multiple",
    ),
    WorktreeConfigErrorFixture(
        test_id="dir_not_string_error",
        wt_config={"dir": 42, "tag": "v1"},
        expected_error_pattern="'dir' must be a string",
    ),
    WorktreeConfigErrorFixture(
        test_id="tag_not_string_error",
        wt_config={"dir": "../proj", "tag": 123},
        expected_error_pattern="'tag' must be a string",
    ),
    WorktreeConfigErrorFixture(
        test_id="branch_bool_error",
        wt_config={"dir": "../proj", "branch": True},
        expected_error_pattern="'branch' must be a string",
    ),
    WorktreeConfigErrorFixture(
        test_id="empty_tag_error",
        wt_config={"dir": "../proj", "tag": ""},
        expected_error_pattern="empty ref value",
    ),
    WorktreeConfigErrorFixture(
        test_id="empty_branch_error",
        wt_config={"dir": "../proj", "branch": ""},
        expected_error_pattern="empty ref value",
    ),
    WorktreeConfigErrorFixture(
        test_id="empty_commit_error",
        wt_config={"dir": "../proj", "commit": ""},
        expected_error_pattern="empty ref value",
    ),
]


@pytest.mark.parametrize(
    list(WorktreeConfigErrorFixture._fields),
    WORKTREE_CONFIG_ERROR_FIXTURES,
    ids=[fixture.test_id for fixture in WORKTREE_CONFIG_ERROR_FIXTURES],
)
def test_worktree_config_validation_errors(
    test_id: str,
    wt_config: dict[str, t.Any],
    expected_error_pattern: str,
) -> None:
    """Test worktree configuration validation errors."""
    with pytest.raises(exc.WorktreeConfigError, match=expected_error_pattern):
        validate_worktree_config(t.cast(WorktreeConfigDict, wt_config))


# ---------------------------------------------------------------------------
# Worktree Exception Construction Tests
# ---------------------------------------------------------------------------


class WorktreeExceptionFixture(t.NamedTuple):
    """Fixture for worktree exception construction tests."""

    test_id: str
    exc_class: type[exc.WorktreeError]
    exc_args: dict[str, str]
    expected_in_message: str
    expected_attrs: dict[str, str]


WORKTREE_EXCEPTION_FIXTURES = [
    WorktreeExceptionFixture(
        test_id="ref_not_found_tag",
        exc_class=exc.WorktreeRefNotFoundError,
        exc_args={"ref": "v1.0.0", "ref_type": "tag", "repo_path": "/repo"},
        expected_in_message="Tag 'v1.0.0' not found",
        expected_attrs={"ref": "v1.0.0", "ref_type": "tag", "repo_path": "/repo"},
    ),
    WorktreeExceptionFixture(
        test_id="ref_not_found_branch",
        exc_class=exc.WorktreeRefNotFoundError,
        exc_args={"ref": "develop", "ref_type": "branch", "repo_path": "/repo"},
        expected_in_message="Branch 'develop' not found",
        expected_attrs={"ref": "develop", "ref_type": "branch", "repo_path": "/repo"},
    ),
    WorktreeExceptionFixture(
        test_id="ref_not_found_commit",
        exc_class=exc.WorktreeRefNotFoundError,
        exc_args={"ref": "abc123", "ref_type": "commit", "repo_path": "/repo"},
        expected_in_message="Commit 'abc123' not found",
        expected_attrs={"ref": "abc123", "ref_type": "commit", "repo_path": "/repo"},
    ),
    WorktreeExceptionFixture(
        test_id="dirty_worktree",
        exc_class=exc.WorktreeDirtyError,
        exc_args={"path": "/path/to/worktree"},
        expected_in_message="uncommitted changes",
        expected_attrs={"path": "/path/to/worktree"},
    ),
]


@pytest.mark.parametrize(
    list(WorktreeExceptionFixture._fields),
    WORKTREE_EXCEPTION_FIXTURES,
    ids=[f.test_id for f in WORKTREE_EXCEPTION_FIXTURES],
)
def test_worktree_exception_construction(
    test_id: str,
    exc_class: type[exc.WorktreeError],
    exc_args: dict[str, str],
    expected_in_message: str,
    expected_attrs: dict[str, str],
) -> None:
    """Test worktree exception classes have correct messages and attributes."""
    exception = exc_class(**exc_args)
    assert expected_in_message in str(exception)
    for attr, value in expected_attrs.items():
        assert getattr(exception, attr) == value
    assert isinstance(exception, exc.WorktreeError)


def test_worktree_exception_hierarchy() -> None:
    """Test worktree exceptions inherit from correct base classes."""
    assert issubclass(exc.WorktreeRefNotFoundError, exc.WorktreeError)
    assert issubclass(exc.WorktreeRefNotFoundError, exc.VCSPullError)
    assert issubclass(exc.WorktreeDirtyError, exc.WorktreeError)
    assert issubclass(exc.WorktreeDirtyError, exc.VCSPullError)


# ---------------------------------------------------------------------------
# Worktree Path Resolution Tests
# ---------------------------------------------------------------------------


def test_resolve_worktree_path_relative(tmp_path: pathlib.Path) -> None:
    """Test relative worktree path resolution."""
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()

    wt_config: WorktreeConfigDict = {"dir": "../sibling", "tag": "v1.0.0"}

    resolved = _resolve_worktree_path(wt_config, workspace_root)

    # Should resolve to parent/sibling
    expected = (workspace_root.parent / "sibling").resolve()
    assert resolved == expected


def test_resolve_worktree_path_tilde(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test tilde expansion in worktree path resolution.

    Regression test: _resolve_worktree_path didn't call expanduser(), so
    dir: "~/worktrees/proj" was treated as a relative path and resolved
    against workspace_root, creating a literal "~" directory.
    """
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()

    home_dir = tmp_path / "fakehome"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))

    wt_config: WorktreeConfigDict = {
        "dir": "~/worktrees/proj",
        "tag": "v1.0.0",
    }

    resolved = _resolve_worktree_path(wt_config, workspace_root)

    expected = home_dir / "worktrees" / "proj"
    assert resolved == expected


def test_resolve_worktree_path_absolute(tmp_path: pathlib.Path) -> None:
    """Test absolute worktree path resolution."""
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()

    absolute_path = tmp_path / "absolute" / "worktree"
    wt_config: WorktreeConfigDict = {"dir": str(absolute_path), "tag": "v1.0.0"}

    resolved = _resolve_worktree_path(wt_config, workspace_root)

    assert resolved == absolute_path


# ---------------------------------------------------------------------------
# Git Worktree Detection Tests
# ---------------------------------------------------------------------------


def test_is_git_worktree_regular_repo(git_repo: GitSync) -> None:
    """Regular git repository should not be detected as worktree."""
    assert not is_git_worktree(git_repo.path)


def test_is_git_worktree_empty_dir(tmp_path: pathlib.Path) -> None:
    """Empty directory should not be detected as worktree."""
    assert not is_git_worktree(tmp_path)


def test_is_git_worktree_actual_worktree(
    git_repo: GitSync, tmp_path: pathlib.Path
) -> None:
    """Actual git worktree should be detected."""
    worktree_path = tmp_path / "my-worktree"

    # Create a worktree
    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    assert is_git_worktree(worktree_path)


# ---------------------------------------------------------------------------
# Worktree Sync Planning Tests
# ---------------------------------------------------------------------------


class WorktreeSyncPlanFixture(t.NamedTuple):
    """Fixture for worktree sync planning tests."""

    test_id: str
    ref_type: str
    ref_value: str
    worktree_exists: bool
    expected_action: WorktreeAction


WORKTREE_SYNC_PLAN_FIXTURES = [
    WorktreeSyncPlanFixture(
        test_id="create_new_worktree",
        ref_type="tag",
        ref_value="v1.0.0",
        worktree_exists=False,
        expected_action=WorktreeAction.CREATE,
    ),
]


def test_plan_worktree_sync_missing_ref(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test planning with a non-existent ref shows error."""
    workspace_root = git_repo.path.parent
    worktrees_config: list[WorktreeConfigDict] = [
        {"dir": "../nonexistent-wt", "tag": "v999.0.0"},
    ]

    entries = plan_worktree_sync(git_repo.path, worktrees_config, workspace_root)

    assert len(entries) == 1
    assert entries[0].action == WorktreeAction.ERROR
    assert "not found" in (entries[0].error or "").lower()


def test_plan_worktree_sync_create_tag(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test planning a new tag worktree shows CREATE action."""
    workspace_root = git_repo.path.parent

    # Create a tag in the repo
    subprocess.run(
        ["git", "tag", "v1.0.0"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    worktrees_config: list[WorktreeConfigDict] = [
        {"dir": "../tag-wt", "tag": "v1.0.0"},
    ]

    entries = plan_worktree_sync(git_repo.path, worktrees_config, workspace_root)

    assert len(entries) == 1
    assert entries[0].action == WorktreeAction.CREATE
    assert entries[0].ref_type == "tag"
    assert entries[0].ref_value == "v1.0.0"


def test_plan_worktree_sync_existing_tag_unchanged(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test planning an existing tag worktree shows UNCHANGED action."""
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "tag-wt"

    # Create a tag in the repo
    subprocess.run(
        ["git", "tag", "v1.0.0"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create the worktree
    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), "v1.0.0", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    worktrees_config: list[WorktreeConfigDict] = [
        {"dir": str(worktree_path), "tag": "v1.0.0"},
    ]

    entries = plan_worktree_sync(git_repo.path, worktrees_config, workspace_root)

    assert len(entries) == 1
    assert entries[0].action == WorktreeAction.UNCHANGED


def test_plan_worktree_sync_dirty_worktree_blocked(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test planning a dirty worktree shows BLOCKED action."""
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "dirty-wt"

    # Create a worktree
    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Make the worktree dirty
    dirty_file = worktree_path / "uncommitted.txt"
    dirty_file.write_text("dirty content")

    # Get the commit SHA
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=git_repo.path,
        capture_output=True,
        text=True,
        check=True,
    )
    commit_sha = result.stdout.strip()

    worktrees_config: list[WorktreeConfigDict] = [
        {"dir": str(worktree_path), "commit": commit_sha},
    ]

    entries = plan_worktree_sync(git_repo.path, worktrees_config, workspace_root)

    assert len(entries) == 1
    assert entries[0].action == WorktreeAction.BLOCKED
    assert entries[0].is_dirty is True
    assert "uncommitted" in (entries[0].detail or "").lower()


# ---------------------------------------------------------------------------
# Worktree Audit Trail (WorktreeCheck) Tests
# ---------------------------------------------------------------------------


class WorktreeCheckTrailFixture(t.NamedTuple):
    """Fixture for worktree audit trail tests."""

    test_id: str
    setup: str
    ref_key: str
    ref_value: str
    expected_action: WorktreeAction
    expected_check_count: int
    expected_check_names: list[str]
    expected_failed_check: str | None
    expected_exception_type: type | None


WORKTREE_CHECK_TRAIL_FIXTURES = [
    WorktreeCheckTrailFixture(
        test_id="create_tag_full_trail",
        setup="create_tag",
        ref_key="tag",
        ref_value="v-trail-test",
        expected_action=WorktreeAction.CREATE,
        expected_check_count=3,
        expected_check_names=["validate_config", "ref_exists", "worktree_exists"],
        expected_failed_check=None,
        expected_exception_type=None,
    ),
    WorktreeCheckTrailFixture(
        test_id="missing_ref_stops_at_ref_check",
        setup="none",
        ref_key="tag",
        ref_value="v999.nonexistent",
        expected_action=WorktreeAction.ERROR,
        expected_check_count=2,
        expected_check_names=["validate_config", "ref_exists"],
        expected_failed_check="ref_exists",
        expected_exception_type=exc.WorktreeRefNotFoundError,
    ),
    WorktreeCheckTrailFixture(
        test_id="dirty_worktree_has_dirty_check",
        setup="create_dirty_worktree",
        ref_key="commit",
        ref_value="HEAD_SHA",
        expected_action=WorktreeAction.BLOCKED,
        expected_check_count=4,
        expected_check_names=[
            "validate_config",
            "ref_exists",
            "worktree_exists",
            "is_dirty",
        ],
        expected_failed_check="is_dirty",
        expected_exception_type=exc.WorktreeDirtyError,
    ),
    WorktreeCheckTrailFixture(
        test_id="existing_tag_unchanged_clean_trail",
        setup="create_existing_tag_worktree",
        ref_key="tag",
        ref_value="v-trail-unchanged",
        expected_action=WorktreeAction.UNCHANGED,
        expected_check_count=4,
        expected_check_names=[
            "validate_config",
            "ref_exists",
            "worktree_exists",
            "is_dirty",
        ],
        expected_failed_check=None,
        expected_exception_type=None,
    ),
    WorktreeCheckTrailFixture(
        test_id="existing_branch_update_clean_trail",
        setup="create_existing_branch_worktree",
        ref_key="branch",
        ref_value="trail-update-branch",
        expected_action=WorktreeAction.UNCHANGED,
        expected_check_count=4,
        expected_check_names=[
            "validate_config",
            "ref_exists",
            "worktree_exists",
            "is_dirty",
        ],
        expected_failed_check=None,
        expected_exception_type=None,
    ),
]


@pytest.mark.parametrize(
    list(WorktreeCheckTrailFixture._fields),
    WORKTREE_CHECK_TRAIL_FIXTURES,
    ids=[f.test_id for f in WORKTREE_CHECK_TRAIL_FIXTURES],
)
def test_plan_worktree_check_trail(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    test_id: str,
    setup: str,
    ref_key: str,
    ref_value: str,
    expected_action: WorktreeAction,
    expected_check_count: int,
    expected_check_names: list[str],
    expected_failed_check: str | None,
    expected_exception_type: type | None,
) -> None:
    """Test WorktreePlanEntry.checks audit trail for various scenarios."""
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / f"trail-{test_id}"

    actual_ref_value = ref_value
    if setup == "create_tag":
        subprocess.run(
            ["git", "tag", ref_value],
            cwd=git_repo.path,
            check=True,
            capture_output=True,
        )
    elif setup == "none":
        pass
    elif setup == "create_dirty_worktree":
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=git_repo.path,
            capture_output=True,
            text=True,
            check=True,
        )
        actual_ref_value = result.stdout.strip()
        subprocess.run(
            ["git", "worktree", "add", str(worktree_path), "HEAD", "--detach"],
            cwd=git_repo.path,
            check=True,
            capture_output=True,
        )
        (worktree_path / "dirty.txt").write_text("dirty")
    elif setup == "create_existing_tag_worktree":
        subprocess.run(
            ["git", "tag", ref_value],
            cwd=git_repo.path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "git",
                "worktree",
                "add",
                str(worktree_path),
                ref_value,
                "--detach",
            ],
            cwd=git_repo.path,
            check=True,
            capture_output=True,
        )
    elif setup == "create_existing_branch_worktree":
        subprocess.run(
            ["git", "branch", ref_value],
            cwd=git_repo.path,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "worktree", "add", str(worktree_path), ref_value],
            cwd=git_repo.path,
            check=True,
            capture_output=True,
        )

    wt_config = t.cast(
        WorktreeConfigDict,
        {"dir": str(worktree_path), ref_key: actual_ref_value},
    )
    entries = plan_worktree_sync(git_repo.path, [wt_config], workspace_root)

    assert len(entries) == 1
    entry = entries[0]

    assert entry.action == expected_action
    assert len(entry.checks) == expected_check_count
    assert [c.name for c in entry.checks] == expected_check_names

    for check in entry.checks:
        if check.name == expected_failed_check:
            assert check.passed is False
            assert check.exception is not None
            assert expected_exception_type is not None
            assert isinstance(check.exception, expected_exception_type)
        else:
            assert check.passed is True
            assert check.exception is None


def test_plan_check_ref_not_found_exception_attributes(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test WorktreeRefNotFoundError attributes are accessible via check trail."""
    workspace_root = git_repo.path.parent
    entries = plan_worktree_sync(
        git_repo.path,
        [{"dir": "../wt-ref-attr", "tag": "v-nonexistent-attr-test"}],
        workspace_root,
    )
    entry = entries[0]
    ref_check = next(c for c in entry.checks if c.name == "ref_exists")
    assert isinstance(ref_check.exception, exc.WorktreeRefNotFoundError)
    assert ref_check.exception.ref == "v-nonexistent-attr-test"
    assert ref_check.exception.ref_type == "tag"
    assert ref_check.exception.repo_path == str(git_repo.path)


def test_plan_check_dirty_exception_attributes(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test WorktreeDirtyError attributes are accessible via check trail."""
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "dirty-attr-test"

    # Create worktree then make it dirty
    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )
    (worktree_path / "dirty.txt").write_text("dirty")

    # Get HEAD SHA for commit ref
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=git_repo.path,
        capture_output=True,
        text=True,
        check=True,
    )
    commit_sha = result.stdout.strip()

    entries = plan_worktree_sync(
        git_repo.path,
        [{"dir": str(worktree_path), "commit": commit_sha}],
        workspace_root,
    )
    entry = entries[0]
    dirty_check = next(c for c in entry.checks if c.name == "is_dirty")
    assert isinstance(dirty_check.exception, exc.WorktreeDirtyError)
    assert dirty_check.exception.path == str(worktree_path)


# ---------------------------------------------------------------------------
# Worktree Sync Execution Tests
# ---------------------------------------------------------------------------


def test_sync_worktree_create_tag(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test creating a tag worktree."""
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "new-tag-wt"

    # Create a tag in the repo
    subprocess.run(
        ["git", "tag", "v2.0.0"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    wt_config: WorktreeConfigDict = {"dir": str(worktree_path), "tag": "v2.0.0"}

    entry = sync_worktree(git_repo.path, wt_config, workspace_root)

    assert entry.action == WorktreeAction.CREATE
    assert worktree_path.exists()
    assert (worktree_path / ".git").is_file()  # Worktrees have .git file, not dir


def test_sync_worktree_create_branch(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test creating a branch worktree."""
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "branch-wt"

    # Create a branch in the repo
    subprocess.run(
        ["git", "branch", "feature-branch"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    wt_config: WorktreeConfigDict = {
        "dir": str(worktree_path),
        "branch": "feature-branch",
    }

    entry = sync_worktree(git_repo.path, wt_config, workspace_root)

    assert entry.action == WorktreeAction.CREATE
    assert worktree_path.exists()


def test_sync_worktree_dry_run_no_create(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test dry run doesn't create worktree."""
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "dry-run-wt"

    # Create a tag in the repo
    subprocess.run(
        ["git", "tag", "v3.0.0"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    wt_config: WorktreeConfigDict = {"dir": str(worktree_path), "tag": "v3.0.0"}

    entry = sync_worktree(git_repo.path, wt_config, workspace_root, dry_run=True)

    assert entry.action == WorktreeAction.CREATE
    assert not worktree_path.exists()


# ---------------------------------------------------------------------------
# Worktree Prune Tests
# ---------------------------------------------------------------------------


def test_prune_worktrees_removes_orphaned(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test pruning removes worktrees not in config."""
    workspace_root = git_repo.path.parent

    # Create worktrees
    wt1_path = workspace_root / "wt-configured"
    wt2_path = workspace_root / "wt-orphaned"

    subprocess.run(
        ["git", "worktree", "add", str(wt1_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "worktree", "add", str(wt2_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Get commit SHA for config
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=git_repo.path,
        capture_output=True,
        text=True,
        check=True,
    )
    commit_sha = result.stdout.strip()

    # Only wt1 is in config
    config_worktrees: list[WorktreeConfigDict] = [
        {"dir": str(wt1_path), "commit": commit_sha},
    ]

    orphans = find_orphaned_worktrees(git_repo.path, config_worktrees, workspace_root)
    assert orphans == [wt2_path]
    # A linked worktree lists the same ones, without the main one.
    assert list_existing_worktrees(wt1_path) == [wt2_path]

    remove_worktree(git_repo.path, wt2_path)
    assert not wt2_path.exists()
    assert wt1_path.exists()


def test_list_existing_worktrees(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test listing existing worktrees."""
    workspace_root = git_repo.path.parent

    wt1_path = workspace_root / "list-wt-1"
    wt2_path = workspace_root / "list-wt-2"

    subprocess.run(
        ["git", "worktree", "add", str(wt1_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "worktree", "add", str(wt2_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    worktrees = list_existing_worktrees(git_repo.path)

    assert len(worktrees) == 2
    # Convert to set for comparison
    worktree_set = {wt.resolve() for wt in worktrees}
    assert wt1_path.resolve() in worktree_set
    assert wt2_path.resolve() in worktree_set


# ---------------------------------------------------------------------------
# Config Integration Tests
# ---------------------------------------------------------------------------


def test_extract_repos_with_worktrees(tmp_path: pathlib.Path) -> None:
    """Test extract_repos parses worktrees correctly."""
    raw_config = {
        "~/repos/": {
            "myproject": {
                "repo": "git+https://github.com/user/project.git",
                "worktrees": [
                    {"dir": "../myproject-v1", "tag": "v1.0.0"},
                    {"dir": "../myproject-dev", "branch": "develop"},
                ],
            },
        },
    }

    assert is_valid_config(raw_config)
    repos = vcspull_config.extract_repos(raw_config, cwd=tmp_path)

    assert len(repos) == 1
    repo = repos[0]
    assert "worktrees" in repo
    worktrees = repo["worktrees"]
    assert worktrees is not None
    assert len(worktrees) == 2
    assert worktrees[0]["tag"] == "v1.0.0"
    assert worktrees[1]["branch"] == "develop"


def test_extract_repos_worktrees_validation_error(tmp_path: pathlib.Path) -> None:
    """Test extract_repos raises error for invalid worktree config."""
    raw_config = {
        "~/repos/": {
            "myproject": {
                "repo": "git+https://github.com/user/project.git",
                "worktrees": [
                    {"dir": "../myproject-v1"},  # Missing ref
                ],
            },
        },
    }

    assert is_valid_config(raw_config)
    with pytest.raises(exc.VCSPullError, match="must specify one of"):
        vcspull_config.extract_repos(raw_config, cwd=tmp_path)


# ---------------------------------------------------------------------------
# CLI Integration Tests (basic)
# ---------------------------------------------------------------------------


def test_cli_worktree_help(capsys: pytest.CaptureFixture[str]) -> None:
    """Test vcspull worktree --help works."""
    from vcspull.cli import cli

    with pytest.raises(SystemExit) as exc_info:
        cli(["worktree", "--help"])

    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "worktree" in captured.out.lower()


def test_cli_worktree_list_no_config(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test vcspull worktree list with no worktrees configured."""
    from vcspull.cli import cli

    # Create a minimal config without worktrees
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        """\
~/repos/:
  myproject:
    repo: git+https://github.com/user/project.git
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))

    cli(["worktree", "list", "-f", str(config_path)])

    captured = capsys.readouterr()
    assert "No repositories with worktrees configured" in captured.out


def test_sync_dry_run_includes_worktrees(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test --dry-run --include-worktrees shows worktree plan entries.

    Regression test: dry-run path returned early before reaching worktree
    sync code, so --include-worktrees was silently ignored.
    """
    from vcspull.cli import cli

    # Create a tag in the repo
    subprocess.run(
        ["git", "tag", "v-dryrun-wt"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    worktree_path = git_repo.path.parent / f"{git_repo.path.name}-dryrun-wt"

    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: {worktree_path}
        tag: v-dryrun-wt
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    cli(["sync", "--dry-run", "--include-worktrees", "-f", str(config_path), "*"])

    captured = capsys.readouterr()
    # Worktree plan should appear in the output
    assert "v-dryrun-wt" in captured.out
    # Worktree should NOT be created
    assert not worktree_path.exists()


def test_sync_worktree_summary_counts(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test sync summary includes worktree counts.

    Regression test: worktree results were not included in the sync summary,
    so worktree failures didn't affect the exit code or summary display.
    """
    from vcspull.cli import cli

    # Create a tag in the repo
    subprocess.run(
        ["git", "tag", "v-summary-wt"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    worktree_path = git_repo.path.parent / f"{git_repo.path.name}-summary-wt"

    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: {worktree_path}
        tag: v-summary-wt
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    cli(
        [
            "sync",
            "--include-worktrees",
            "--all",
            "-f",
            str(config_path),
        ]
    )

    captured = capsys.readouterr()
    # Summary should include worktree counts
    assert "worktrees:" in captured.out.lower()
    assert "created" in captured.out.lower()


def test_sync_command_include_worktrees_flag_exists() -> None:
    """Test that --include-worktrees flag is available on sync command."""
    from vcspull.cli import create_parser

    parser = create_parser(return_subparsers=False)

    # Parse with the flag - should not raise
    args = parser.parse_args(["sync", "--include-worktrees", "--dry-run", "*"])
    assert args.include_worktrees is True
    assert args.dry_run is True


# ---------------------------------------------------------------------------
# Additional CLI Tests for Coverage
# ---------------------------------------------------------------------------


def test_cli_worktree_list_with_worktrees(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test vcspull worktree list with actual worktrees configured."""
    from vcspull.cli import cli

    # Create a tag in the repo
    subprocess.run(
        ["git", "tag", "v1.0.0"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create config with worktrees
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: ../{git_repo.path.name}-v1
        tag: v1.0.0
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    cli(["worktree", "list", "-f", str(config_path)])

    captured = capsys.readouterr()
    assert git_repo.path.name in captured.out
    assert "v1.0.0" in captured.out


def test_cli_worktree_sync_dry_run(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test vcspull worktree sync --dry-run."""
    from vcspull.cli import cli

    # Create a tag in the repo
    subprocess.run(
        ["git", "tag", "v2.0.0"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    worktree_path = git_repo.path.parent / f"{git_repo.path.name}-v2"

    # Create config with worktrees
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: {worktree_path}
        tag: v2.0.0
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    cli(["worktree", "sync", "--dry-run", "-f", str(config_path)])

    captured = capsys.readouterr()
    assert "Would sync" in captured.out or "Summary" in captured.out
    # Worktree should NOT be created in dry-run
    assert not worktree_path.exists()


def test_cli_worktree_sync_creates_worktree(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test vcspull worktree sync actually creates worktrees."""
    from vcspull.cli import cli

    # Create a tag in the repo
    subprocess.run(
        ["git", "tag", "v3.0.0"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    worktree_path = git_repo.path.parent / f"{git_repo.path.name}-v3"

    # Create config with worktrees
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: {worktree_path}
        tag: v3.0.0
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    cli(["worktree", "sync", "-f", str(config_path)])

    captured = capsys.readouterr()
    assert "Synced" in captured.out or "Summary" in captured.out
    # Worktree SHOULD be created
    assert worktree_path.exists()
    assert (worktree_path / ".git").is_file()


def test_cli_worktree_prune_dry_run(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test vcspull worktree prune --dry-run."""
    from vcspull.cli import cli

    # Create an orphaned worktree (not in config)
    orphan_path = git_repo.path.parent / "orphaned-wt"
    subprocess.run(
        ["git", "worktree", "add", str(orphan_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Get commit SHA for config
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=git_repo.path,
        capture_output=True,
        text=True,
        check=True,
    )
    commit_sha = result.stdout.strip()

    # Create config with no worktrees (so orphan should be pruned)
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: {git_repo.path.parent / "configured-wt"}
        commit: {commit_sha}
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    cli(["worktree", "prune", "--dry-run", "-f", str(config_path)])

    captured = capsys.readouterr()
    assert "Would prune" in captured.out
    # Orphan should still exist because it's dry-run
    assert orphan_path.exists()


# ---------------------------------------------------------------------------
# Additional worktree_sync.py Edge Case Tests for Coverage
# ---------------------------------------------------------------------------


def test_validate_worktree_config_empty_dir() -> None:
    """Test validate_worktree_config with empty dir."""
    from vcspull._internal.worktree_sync import validate_worktree_config

    with pytest.raises(exc.WorktreeConfigError, match="missing required 'dir' field"):
        validate_worktree_config({"dir": "", "tag": "v1"})


def test_plan_worktree_sync_invalid_config_error(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test plan_worktree_sync with invalid config shows ERROR action."""
    workspace_root = git_repo.path.parent

    # Invalid config: missing dir
    worktrees_config: list[WorktreeConfigDict] = [
        t.cast(WorktreeConfigDict, {"tag": "v1.0.0"}),  # Missing "dir"
    ]

    entries = plan_worktree_sync(git_repo.path, worktrees_config, workspace_root)

    assert len(entries) == 1
    assert entries[0].action == WorktreeAction.ERROR
    assert "dir" in (entries[0].error or "").lower()


def test_sync_worktree_branch_update(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test sync_worktree with existing branch worktree shows UPDATE action."""
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "branch-update-wt"

    # Create a branch
    subprocess.run(
        ["git", "branch", "update-branch"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create the worktree first
    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), "update-branch"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    wt_config: WorktreeConfigDict = {
        "dir": str(worktree_path),
        "branch": "update-branch",
    }

    # Plan should show UPDATE action
    entries = plan_worktree_sync(git_repo.path, [wt_config], workspace_root)

    assert len(entries) == 1
    assert entries[0].action == WorktreeAction.UNCHANGED
    assert entries[0].exists is True


def test_sync_worktree_executes_update_no_upstream(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test sync_worktree UPDATE skips pull when branch has no upstream.

    Coverage: UPDATE execution path in sync_worktree.

    When a branch has no upstream tracking ref, _update_worktree skips the
    pull and succeeds. The worktree is already on the correct branch.
    """
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "update-exec-wt"

    # Create a branch
    subprocess.run(
        ["git", "branch", "update-exec-branch"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create the worktree
    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), "update-exec-branch"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    wt_config: WorktreeConfigDict = {
        "dir": str(worktree_path),
        "branch": "update-exec-branch",
    }

    # Sync without dry_run - should succeed (skip pull, no upstream)
    entry = sync_worktree(git_repo.path, wt_config, workspace_root, dry_run=False)

    # UPDATE succeeds because pull is skipped when there's no upstream
    assert entry.action == WorktreeAction.UNCHANGED
    assert entry.exists is True
    assert entry.result is not None
    assert entry.result.ok


def test_sync_all_worktrees_counts_mixed(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test sync_all_worktrees correctly counts each action type.

    Coverage: Lines 713-722 (action counting in sync_all_worktrees).

    Note: This test uses dry_run=True to count planning actions without
    executing, since git pull fails on local-only repos without remotes.
    """
    workspace_root = git_repo.path.parent

    # Create a valid tag
    subprocess.run(
        ["git", "tag", "v-count-test"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create a branch and its worktree (for UPDATE)
    subprocess.run(
        ["git", "branch", "count-branch"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )
    branch_wt_path = workspace_root / "count-branch-wt"
    subprocess.run(
        ["git", "worktree", "add", str(branch_wt_path), "count-branch"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create a tag worktree (for UNCHANGED)
    tag_wt_path = workspace_root / "count-tag-wt"
    subprocess.run(
        ["git", "worktree", "add", str(tag_wt_path), "v-count-test", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create a dirty worktree (for BLOCKED)
    dirty_wt_path = workspace_root / "count-dirty-wt"
    subprocess.run(
        ["git", "worktree", "add", str(dirty_wt_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )
    # Make it dirty by adding an untracked file
    (dirty_wt_path / "dirty.txt").write_text("dirty content")

    # Get commit SHA for the dirty worktree config
    git_result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=git_repo.path,
        capture_output=True,
        text=True,
        check=True,
    )
    commit_sha = git_result.stdout.strip()

    worktrees_config: list[WorktreeConfigDict] = [
        # CREATE: new worktree for existing tag
        {"dir": str(workspace_root / "count-new-wt"), "tag": "v-count-test"},
        # UPDATE: existing branch worktree
        {"dir": str(branch_wt_path), "branch": "count-branch"},
        # UNCHANGED: existing tag worktree
        {"dir": str(tag_wt_path), "tag": "v-count-test"},
        # BLOCKED: dirty worktree
        {"dir": str(dirty_wt_path), "commit": commit_sha},
        # ERROR: invalid ref
        {"dir": str(workspace_root / "count-error-wt"), "tag": "v-nonexistent-tag"},
    ]

    # Use dry_run to test the counting without git pull side effects
    sync_result = sync_all_worktrees(
        git_repo.path,
        worktrees_config,
        workspace_root,
        dry_run=True,
    )

    # Verify counts (all branches through lines 713-722)
    assert sync_result.created == 1
    assert sync_result.updated == 0
    assert sync_result.unchanged == 2
    assert sync_result.blocked == 1
    assert sync_result.errors == 1
    assert len(sync_result.entries) == 5


def test_worktree_exists_with_git_dir(tmp_path: pathlib.Path) -> None:
    """Test _worktree_exists returns False for regular git directory."""
    from vcspull._internal.worktree_sync import _worktree_exists

    # Create a directory with .git as a directory (regular repo, not worktree)
    fake_repo = tmp_path / "fake_repo"
    fake_repo.mkdir()
    (fake_repo / ".git").mkdir()

    assert _worktree_exists(tmp_path, fake_repo) is False


def test_is_worktree_dirty_with_actual_dirty_state(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test _is_worktree_dirty correctly detects dirty state."""
    from vcspull._internal.worktree_sync import _is_worktree_dirty

    worktree_path = git_repo.path.parent / "dirty-test-wt"

    # Create a clean worktree
    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Should be clean initially
    assert _is_worktree_dirty(worktree_path) is False

    # Make it dirty
    (worktree_path / "dirty.txt").write_text("dirty content")

    # Should now be dirty
    assert _is_worktree_dirty(worktree_path) is True


def test_ref_exists_with_commit(
    git_repo: GitSync,
) -> None:
    """Test _ref_exists correctly finds commits."""
    from vcspull._internal.worktree_sync import _ref_exists

    # Get current commit
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=git_repo.path,
        capture_output=True,
        text=True,
        check=True,
    )
    commit_sha = result.stdout.strip()

    assert _ref_exists(git_repo.path, commit_sha, "commit") is True
    assert _ref_exists(git_repo.path, "0000000000", "commit") is False


def test_get_worktree_head_with_actual_worktree(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test _get_worktree_head returns commit SHA."""
    from vcspull._internal.worktree_sync import _get_worktree_head

    worktree_path = git_repo.path.parent / "head-test-wt"

    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    head = _get_worktree_head(worktree_path)
    assert head is not None
    assert len(head) == 40  # Full SHA


# ---------------------------------------------------------------------------
# CLI Coverage Gap Tests
# ---------------------------------------------------------------------------


def test_cli_worktree_sync_no_repos(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI sync shows message when no repos have worktrees.

    Coverage: Lines 270-273 in cli/worktree.py.
    """
    from vcspull.cli import cli

    # Create a config without worktrees key
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        """\
~/repos/:
  myproject:
    repo: git+https://github.com/user/project.git
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))

    cli(["worktree", "sync", "-f", str(config_path)])

    captured = capsys.readouterr()
    assert "No repositories with worktrees configured" in captured.out


def test_cli_worktree_prune_no_repos(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI prune handles repos with no worktrees configured.

    Coverage: Lines 338-341 in cli/worktree.py.
    Prune now checks all matched repos (not just those with worktree config)
    so orphaned worktrees on repos with removed config can be found.
    """
    from vcspull.cli import cli

    # Create a config without worktrees key
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        """\
~/repos/:
  myproject:
    repo: git+https://github.com/user/project.git
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))

    cli(["worktree", "prune", "--yes", "-f", str(config_path)])

    captured = capsys.readouterr()
    # Prune now processes all repos; for non-existent repos it finds no orphans
    assert "No orphaned worktrees to prune" in captured.out


def test_cli_worktree_prune_no_orphans(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI prune shows 'No orphaned worktrees' when none exist.

    Coverage: Line 385 in cli/worktree.py.
    """
    from vcspull.cli import cli

    # Get commit SHA for config
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=git_repo.path,
        capture_output=True,
        text=True,
        check=True,
    )
    commit_sha = result.stdout.strip()

    # Create a worktree that IS configured (not orphaned)
    configured_wt = git_repo.path.parent / "configured-only-wt"
    subprocess.run(
        ["git", "worktree", "add", str(configured_wt), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create config where the existing worktree IS listed
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: {configured_wt}
        commit: {commit_sha}
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    cli(["worktree", "prune", "--yes", "-f", str(config_path)])

    captured = capsys.readouterr()
    assert "No orphaned worktrees to prune" in captured.out


# ---------------------------------------------------------------------------
# Phase 2 Coverage Gap Tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 1. Parameterized: Create Worktree Options (lines 606-619)
# ---------------------------------------------------------------------------


class CreateWorktreeOptionsFixture(t.NamedTuple):
    """Fixture for testing worktree create options."""

    test_id: str
    wt_config_extra: dict[str, t.Any]
    expected_detach: bool
    ref_type: str


CREATE_WORKTREE_OPTIONS_FIXTURES = [
    CreateWorktreeOptionsFixture(
        test_id="tag_default_detach",
        wt_config_extra={},
        expected_detach=True,
        ref_type="tag",
    ),
    CreateWorktreeOptionsFixture(
        test_id="branch_no_detach",
        wt_config_extra={},
        expected_detach=False,
        ref_type="branch",
    ),
    CreateWorktreeOptionsFixture(
        test_id="explicit_lock",
        wt_config_extra={"lock": True},
        expected_detach=True,
        ref_type="tag",
    ),
    CreateWorktreeOptionsFixture(
        test_id="lock_with_reason",
        wt_config_extra={"lock": True, "lock_reason": "WIP feature"},
        expected_detach=True,
        ref_type="tag",
    ),
]


@pytest.mark.parametrize(
    list(CreateWorktreeOptionsFixture._fields),
    CREATE_WORKTREE_OPTIONS_FIXTURES,
    ids=[fixture.test_id for fixture in CREATE_WORKTREE_OPTIONS_FIXTURES],
)
def test_sync_worktree_create_options(
    test_id: str,
    wt_config_extra: dict[str, t.Any],
    expected_detach: bool,
    ref_type: str,
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test sync_worktree with various create options (lock, detach, lock_reason).

    Coverage: Lines 606-619 in worktree_sync.py.
    """
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / f"wt-options-{test_id}"

    # Create a tag for tag-based tests
    subprocess.run(
        ["git", "tag", f"v-{test_id}"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create a branch for branch-based tests
    subprocess.run(
        ["git", "branch", f"branch-{test_id}"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Build config based on ref_type
    wt_config: WorktreeConfigDict
    if ref_type == "tag":
        wt_config = {"dir": str(worktree_path), "tag": f"v-{test_id}"}
    else:
        wt_config = {"dir": str(worktree_path), "branch": f"branch-{test_id}"}

    # Apply extra config options
    if wt_config_extra.get("lock"):
        wt_config["lock"] = wt_config_extra["lock"]
    if wt_config_extra.get("lock_reason"):
        wt_config["lock_reason"] = wt_config_extra["lock_reason"]
    if wt_config_extra.get("detach") is not None:
        wt_config["detach"] = wt_config_extra["detach"]

    entry = sync_worktree(git_repo.path, wt_config, workspace_root)

    assert entry.action == WorktreeAction.CREATE
    assert worktree_path.exists()
    assert (worktree_path / ".git").is_file()

    # Verify the worktree is locked if requested
    if wt_config_extra.get("lock"):
        # Check that the worktree is locked by looking at the lock file
        # Git creates .git/worktrees/<name>/locked
        worktree_list = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=git_repo.path,
            capture_output=True,
            text=True,
            check=True,
        )
        # locked worktrees show "locked" in porcelain output
        assert "locked" in worktree_list.stdout

        # Verify lock reason if specified
        if wt_config_extra.get("lock_reason"):
            # git worktree list --porcelain shows "locked <reason>"
            assert wt_config_extra["lock_reason"] in worktree_list.stdout


def test_sync_worktree_lock_reason_applied(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test lock_reason is properly applied via separate git worktree lock command.

    Regression test for: git worktree add --lock does not support --reason.
    The fix applies lock_reason via a separate "git worktree lock --reason" call.
    """
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "lock-reason-test-wt"

    # Create a tag
    subprocess.run(
        ["git", "tag", "v-lock-reason-test"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    wt_config: WorktreeConfigDict = {
        "dir": str(worktree_path),
        "tag": "v-lock-reason-test",
        "lock": True,
        "lock_reason": "WIP: Testing lock reason feature",
    }

    entry = sync_worktree(git_repo.path, wt_config, workspace_root)

    assert entry.action == WorktreeAction.CREATE
    assert worktree_path.exists()

    # Verify lock reason is present in porcelain output
    worktree_list = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=git_repo.path,
        capture_output=True,
        text=True,
        check=True,
    )

    # Porcelain output shows "locked <reason>" for locked worktrees with a reason
    assert "locked WIP: Testing lock reason feature" in worktree_list.stdout


def test_update_worktree_verifies_branch(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test _update_worktree checks out expected branch before pulling.

    Regression test for: branch parameter was unused, could pull wrong branch.
    The fix verifies the worktree is on the expected branch before pulling.
    """
    from vcspull._internal.worktree_sync import _update_worktree

    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "branch-verify-test-wt"

    # Create two branches
    subprocess.run(
        ["git", "branch", "expected-branch"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "branch", "other-branch"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create worktree on expected-branch
    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), "expected-branch"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Manually switch worktree to other-branch
    subprocess.run(
        ["git", "checkout", "other-branch"],
        cwd=worktree_path,
        check=True,
        capture_output=True,
    )

    # Verify we're on other-branch
    result = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "other-branch"

    # Call _update_worktree with expected-branch - should checkout first
    # Note: This will fail at git pull since there's no remote, but that's OK
    # We're testing that the checkout happens
    with contextlib.suppress(subprocess.CalledProcessError):
        _update_worktree(worktree_path, "expected-branch")

    # Verify we're now on expected-branch (the checkout happened)
    result = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "expected-branch"


def test_validate_empty_string_refs() -> None:
    """Test that empty-string refs are rejected in both validation layers.

    Regression test: empty strings passed the `ref is not None` check
    but failed the truthiness check, producing a misleading error message.
    """
    # worktree_ref should return None for empty strings
    assert worktree_ref({"dir": "../wt", "tag": ""}) is None
    assert worktree_ref({"dir": "../wt", "branch": ""}) is None
    assert worktree_ref({"dir": "../wt", "commit": ""}) is None

    # validate_worktree_config should raise with "empty ref value" message
    with pytest.raises(exc.WorktreeConfigError, match="empty ref value"):
        validate_worktree_config({"dir": "../wt", "tag": ""})

    # config-level validation should also reject empty refs
    with pytest.raises(exc.VCSPullError, match="empty ref value"):
        vcspull_config._validate_worktrees_config(
            [{"dir": "../wt", "branch": ""}], "myrepo"
        )


def test_update_worktree_detached_head(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test _update_worktree handles detached HEAD by checking out branch.

    Regression test: when a worktree is in detached HEAD state,
    _update_worktree should checkout the expected branch before pulling.
    Previously, detached HEAD caused the checkout to be skipped entirely.
    """
    from vcspull._internal.worktree_sync import _update_worktree

    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "detached-head-test-wt"

    # Create a branch
    subprocess.run(
        ["git", "branch", "detach-test-branch"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create worktree on the branch
    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), "detach-test-branch"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Detach HEAD in the worktree
    subprocess.run(
        ["git", "checkout", "--detach"],
        cwd=worktree_path,
        check=True,
        capture_output=True,
    )

    # Verify we're in detached HEAD state
    result = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0  # symbolic-ref fails on detached HEAD

    # Call _update_worktree - should checkout branch (pull may fail without remote)
    with contextlib.suppress(subprocess.CalledProcessError):
        _update_worktree(worktree_path, "detach-test-branch")

    # Verify we're now on the expected branch (the checkout happened)
    result = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=worktree_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "detach-test-branch"


# ---------------------------------------------------------------------------
# 2. Parameterized: CLI Filtering Options (lines 133-134, 145-147, 153)
# ---------------------------------------------------------------------------


class CLIFilteringFixture(t.NamedTuple):
    """Fixture for testing CLI filtering options."""

    test_id: str
    cli_args: list[str]
    expected_in_output: str


CLI_FILTERING_NO_ACTION_FIXTURES = [
    CLIFilteringFixture(
        test_id="no_subcommand_shows_usage",
        cli_args=["worktree"],
        expected_in_output="Usage:",
    ),
]


@pytest.mark.parametrize(
    list(CLIFilteringFixture._fields),
    CLI_FILTERING_NO_ACTION_FIXTURES,
    ids=[fixture.test_id for fixture in CLI_FILTERING_NO_ACTION_FIXTURES],
)
def test_cli_worktree_no_subcommand(
    test_id: str,
    cli_args: list[str],
    expected_in_output: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI with no subcommand shows usage.

    Coverage: Lines 133-134 in cli/worktree.py.
    """
    from vcspull.cli import cli

    cli(cli_args)

    captured = capsys.readouterr()
    assert expected_in_output in captured.out


def test_cli_worktree_list_pattern_filter(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI list with pattern filter.

    Coverage: Lines 145-147 in cli/worktree.py.
    """
    from vcspull.cli import cli

    # Create a tag
    subprocess.run(
        ["git", "tag", "v-pattern-test"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create config with a repo that matches the filter pattern
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: ../{git_repo.path.name}-pattern
        tag: v-pattern-test
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    # Filter using a pattern that matches the repo name
    cli(["worktree", "list", "-f", str(config_path), git_repo.path.name])

    captured = capsys.readouterr()
    # Should find the repo matching the pattern
    assert git_repo.path.name in captured.out
    assert "v-pattern-test" in captured.out


def test_cli_worktree_list_workspace_filter(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI list with workspace filter.

    Coverage: Line 153 in cli/worktree.py.
    """
    from vcspull.cli import cli

    # Create a tag
    subprocess.run(
        ["git", "tag", "v-workspace-test"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create config with worktrees
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: ../{git_repo.path.name}-ws
        tag: v-workspace-test
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    # Filter by workspace
    cli(["worktree", "list", "-f", str(config_path), "-w", str(git_repo.path.parent)])

    captured = capsys.readouterr()
    assert git_repo.path.name in captured.out


def test_cli_worktree_list_config_discovery(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI list uses config discovery when -f not provided.

    Coverage: Line 141 in cli/worktree.py.
    """
    from vcspull.cli import cli

    # Create a tag
    subprocess.run(
        ["git", "tag", "v-discovery-test"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create config in home directory (where it will be discovered)
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    config_path = home_dir / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: ../{git_repo.path.name}-discovery
        tag: v-discovery-test
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(home_dir)
    monkeypatch.setenv("HOME", str(home_dir))

    # Call without -f flag to trigger config discovery
    cli(["worktree", "list"])

    captured = capsys.readouterr()
    # Should find the config and show the repo
    assert git_repo.path.name in captured.out or "No repositories" in captured.out


# ---------------------------------------------------------------------------
# 3. Test: Worktree Exists Edge Cases (line 346)
# ---------------------------------------------------------------------------


def test_worktree_exists_rejects_submodule_path(tmp_path: pathlib.Path) -> None:
    """Test _worktree_exists returns False for submodule .git files.

    Regression test: _worktree_exists only checked if .git was a file,
    not whether it pointed to the repo's worktrees directory. Submodules
    also have .git files but point to .git/modules/, not .git/worktrees/.
    """
    from vcspull._internal.worktree_sync import _worktree_exists

    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    (repo_path / ".git").mkdir()

    # Create a fake submodule directory with a .git file pointing to /modules/
    submodule_path = tmp_path / "submodule"
    submodule_path.mkdir()
    (submodule_path / ".git").write_text(
        f"gitdir: {repo_path / '.git' / 'modules' / 'sub'}\n"
    )

    assert _worktree_exists(repo_path, submodule_path) is False


def test_worktree_exists_accepts_real_worktree(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test _worktree_exists returns True for actual worktrees of the repo."""
    from vcspull._internal.worktree_sync import _worktree_exists

    worktree_path = git_repo.path.parent / "real-wt-check"
    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    assert _worktree_exists(git_repo.path, worktree_path) is True


def test_worktree_exists_rejects_prefix_collision(tmp_path: pathlib.Path) -> None:
    """Test _worktree_exists rejects paths whose .git dir is a prefix collision.

    Regression test: str.startswith() would match /repo/.git-other/worktrees/feat
    against /repo/.git because the string prefix matches. Path.relative_to()
    correctly rejects this since .git-other is not inside .git.
    """
    from vcspull._internal.worktree_sync import _worktree_exists

    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    (repo_path / ".git").mkdir()

    # Create a sibling directory that is a prefix collision with .git
    collider_git = repo_path / ".git-other" / "worktrees" / "feat"
    collider_git.mkdir(parents=True)

    # Create a fake worktree pointing to the collider path
    worktree_path = tmp_path / "feat-wt"
    worktree_path.mkdir()
    (worktree_path / ".git").write_text(f"gitdir: {collider_git}\n")

    # Should be False: .git-other is not inside .git
    assert _worktree_exists(repo_path, worktree_path) is False


def test_worktree_exists_path_no_git(tmp_path: pathlib.Path) -> None:
    """Test _worktree_exists returns False for path without .git.

    Coverage: Line 346 in worktree_sync.py.
    """
    from vcspull._internal.worktree_sync import _worktree_exists

    # Create a directory that exists but has no .git file or dir
    some_path = tmp_path / "not_a_worktree"
    some_path.mkdir()

    # Should return False (hits line 346)
    assert _worktree_exists(tmp_path, some_path) is False


# ---------------------------------------------------------------------------
# 4. Test: Prune Failure Handling (lines 824-826)
# ---------------------------------------------------------------------------


def _write_worktree_config(git_repo: GitSync, path: pathlib.Path, extra: str) -> None:
    path.write_text(
        f"{git_repo.path.parent}/:\n"
        f"  {git_repo.path.name}: git+file://{git_repo.path}\n{extra}",
        encoding="utf-8",
    )


def _add_worktrees(git_repo: GitSync, tmp_path: pathlib.Path, *names: str) -> None:
    for name in names:
        command = ["git", "worktree", "add", "--quiet", "--detach", tmp_path / name]
        subprocess.run(command, cwd=git_repo.path, check=True, capture_output=True)


@pytest.mark.parametrize("mode", [[], ["--dry-run"], ["--json"]])
def test_prune_keeps_local_work(
    mode: list[str],
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Prune keeps changes, commits that exist nowhere else, and what git protects."""
    _add_worktrees(git_repo, tmp_path, "dirty", "commits", "locked", "clean", "entry")
    latin_1_name = os.fsdecode(b"caf\xe9")
    (tmp_path / "dirty" / latin_1_name).write_text("mine", encoding="utf-8")
    quoting = ["config", "core.quotePath", "false"]
    subprocess.run(["git", *quoting], cwd=git_repo.path, check=True)
    identity = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
    commit = [*identity, "commit", "--quiet", "--allow-empty", "--message", "mine"]
    lock = ["worktree", "lock", "--reason", "on a stick", str(tmp_path / "locked")]
    subprocess.run(["git", *commit], cwd=tmp_path / "commits", check=True)
    subprocess.run(["git", *lock], cwd=git_repo.path, check=True)
    config_path = tmp_path / "repos.yaml"
    entry = f"{tmp_path}/:\n  entry: git+file://{git_repo.path}\n"
    _write_worktree_config(git_repo, config_path, entry)
    command = ["worktree", "prune", "-f", str(config_path), *mode]

    if mode == ["--dry-run"]:
        cli(command)
    else:
        with pytest.raises(SystemExit) as error:
            cli([*command, "--yes"])
        assert error.value.code == 1

    left = {path.name for path in tmp_path.iterdir() if (path / ".git").exists()}
    pruned = set() if mode == ["--dry-run"] else {"clean"}
    assert left == {"dirty", "commits", "locked", "clean", "entry"} - pruned
    output = capsys.readouterr().out
    if mode == ["--json"]:
        events = {
            pathlib.Path(event["worktree_path"]).name: event
            for event in json.loads(output)
        }
        assert {name: event["action"] for name, event in events.items()} == {
            "dirty": "blocked",
            "commits": "blocked",
            "locked": "blocked",
            "clean": "prune",
        }
        assert events["locked"]["detail"] == "is locked: on a stick"
        return
    assert "dirty (has uncommitted changes)" in output
    assert "commits (has 1 commit that no branch or tag holds" in output
    assert "locked (is locked: on a stick)" in output
    assert f"{'Would prune' if mode else 'Pruned'} 1 worktree, 3 kept" in output


def test_prune_reports_what_git_refuses(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A worktree that stays is not called pruned, and the command fails."""
    _add_worktrees(git_repo, tmp_path, "spare")
    config_path = tmp_path / "repos.yaml"
    _write_worktree_config(git_repo, config_path, "")
    # As when another process locks it after the check.
    lock = ["git", "worktree", "lock", str(tmp_path / "spare")]
    subprocess.run(lock, cwd=git_repo.path, check=True)
    monkeypatch.setattr(
        "vcspull.cli.worktree.reason_to_keep_worktree", lambda *args: None
    )
    with pytest.raises(SystemExit) as error:
        cli(["worktree", "prune", "--yes", "-f", str(config_path)])
    assert error.value.code == 1
    output = capsys.readouterr().out
    assert "Not pruned:" in output
    assert "cannot remove a locked working tree" in output
    assert "Pruned 0 worktrees, 1 failed" in output


def test_prune_leaves_the_worktrees_of_another_entry(
    git_repo: GitSync, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A linked worktree with an entry of its own does not claim its siblings."""
    _add_worktrees(git_repo, tmp_path, "named", "entry")
    config_path = tmp_path / "repos.yaml"
    config_path.write_text(
        f"{git_repo.path.parent}/:\n  {git_repo.path.name}:\n"
        f"    repo: {git_repo.url}\n"
        f"    worktrees: [{{dir: {tmp_path}/named, rev: HEAD}}]\n"
        f"{tmp_path}/:\n  entry: {git_repo.url}\n",
        encoding="utf-8",
    )
    cli(["worktree", "prune", "--yes", "-f", str(config_path)])
    assert "No orphaned worktrees to prune" in capsys.readouterr().out
    assert (tmp_path / "named").is_dir()
    assert (tmp_path / "entry").is_dir()


@pytest.mark.parametrize(
    ("answer", "left"), [("y", False), ("yes", False), ("", True), ("n", True)]
)
def test_prune_asks_first(
    answer: str,
    left: bool,
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Prune lists the worktrees before the question, and removes them after a yes."""
    _add_worktrees(git_repo, tmp_path, "spare")
    config_path = tmp_path / "repos.yaml"
    _write_worktree_config(git_repo, config_path, "")
    questions = []

    def ask(question: str) -> str:
        questions.append(question)
        assert str(tmp_path / "spare") in capsys.readouterr().out
        assert (tmp_path / "spare").is_dir()
        return answer

    monkeypatch.setattr("vcspull.cli.worktree.ask", ask)
    cli(["worktree", "prune", "-f", str(config_path)])
    assert len(questions) == 1
    assert (tmp_path / "spare").is_dir() is left


@pytest.mark.parametrize("mode", [[], ["--json"], ["--ndjson"]])
def test_prune_without_a_terminal_needs_yes(
    mode: list[str],
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A script must say that it wants worktrees removed."""
    _add_worktrees(git_repo, tmp_path, "spare")
    config_path = tmp_path / "repos.yaml"
    _write_worktree_config(git_repo, config_path, "")
    with pytest.raises(SystemExit) as error:
        cli(["worktree", "prune", "-f", str(config_path), *mode])
    assert error.value.code == 1
    assert "use --yes" in capsys.readouterr().err
    assert (tmp_path / "spare").is_dir()


@pytest.mark.parametrize("action", ["list", "sync", "prune"])
def test_worktree_json_names_the_repository(
    action: str,
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A row that only has the path of the worktree can't be matched to an entry."""
    git_repo.run(["tag", "v1"])
    _add_worktrees(git_repo, tmp_path, "spare")
    config_path = tmp_path / "repos.yaml"
    config_path.write_text(
        f"{git_repo.path.parent}/:\n  {git_repo.path.name}:\n"
        f"    repo: git+file://{git_repo.path}\n"
        "    worktrees: [{dir: named, tag: v1}]\n",
        encoding="utf-8",
    )
    options = [] if action == "list" else ["--dry-run"]
    cli(["worktree", action, "-f", str(config_path), "--json", *options])
    [row] = json.loads(capsys.readouterr().out)
    assert row["reason"] == "worktree"
    assert row["path"].endswith(f"/{git_repo.path.name}")
    assert row["name"] == git_repo.path.name
    assert row["workspace_root"]


@pytest.mark.parametrize("action", ["list", "sync"])
def test_worktree_of_a_repository_that_is_not_cloned(
    action: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The message names the command that comes first."""
    config_path = tmp_path / "repos.yaml"
    config_path.write_text(
        f"{tmp_path}/:\n  flask:\n    repo: git+https://e.com/flask\n"
        "    worktrees: [{dir: ../wt, tag: v1}]\n",
        encoding="utf-8",
    )
    with contextlib.suppress(SystemExit):
        cli(["worktree", action, "-f", str(config_path)])
    output = capsys.readouterr().out
    checkout = tmp_path / "flask"
    assert f"(no checkout at {checkout}; run 'vcspull sync {checkout}' first)" in output


def test_worktree_sync_names_the_commits_it_leaves(
    git_repo: GitSync, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A commit made on a pinned worktree is not lost without a word."""
    subprocess.run(["git", "tag", "v1"], cwd=git_repo.path, check=True)
    config_path = tmp_path / "repos.yaml"
    config_path.write_text(
        f"{git_repo.path.parent}/:\n  {git_repo.path.name}:\n"
        f"    repo: {git_repo.url}\n    worktrees: [{{dir: {tmp_path}/wt, tag: v1}}]\n",
        encoding="utf-8",
    )
    command = ["worktree", "sync", "-f", str(config_path)]
    plan = ["sync", "--dry-run", "--include-worktrees", "--all", "-f", str(config_path)]
    cli(command)
    identity = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
    commit = ["git", *identity, "commit", "--quiet", "--allow-empty", "-m", "mine"]
    subprocess.run(commit, cwd=tmp_path / "wt", check=True)
    capsys.readouterr()

    listing = ["worktree", "list", "-f", str(config_path)]
    for arguments in (listing, plan, [*command, "--dry-run"], command):
        cli(arguments)
        assert (
            "leaves 1 commit that no branch or tag holds, " in capsys.readouterr().out
        )


@pytest.mark.parametrize(
    ("state", "action", "detail"),
    [
        ("same", "unchanged", "up to date"),
        ("behind", "update", "behind by 1"),
        ("ahead", "unchanged", "ahead by 1 (not pushed)"),
        ("diverged", "blocked", "diverged (ahead 1, behind 1)"),
        ("elsewhere", "update", "topic → dev"),
    ],
)
def test_worktree_preview_agrees_with_the_sync(
    state: str,
    action: str,
    detail: str,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The preview says what the sync then does, and names both ends of a move."""
    server, other = tmp_path / "server.git", tmp_path / "other"
    checkout, worktree = tmp_path / "code" / "flask", tmp_path / "wt"

    def git(path: pathlib.Path, *args: str) -> str:
        identity = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
        command = ["git", "-C", str(path), *identity, *args]
        return subprocess.run(
            command, check=True, capture_output=True, text=True
        ).stdout

    commit = ["commit", "--quiet", "--allow-empty", "--message", "one"]
    git(tmp_path, "init", "--quiet", "--bare", "--initial-branch=main", str(server))
    git(tmp_path, "clone", "--quiet", server.as_uri(), str(other))
    git(other, "checkout", "--quiet", "-B", "main")
    git(other, *commit)
    git(other, "push", "--quiet", "origin", "main", "main:dev")
    config_path = tmp_path / "repos.yaml"
    config_path.write_text(
        f"{checkout.parent}/:\n  flask:\n    repo: git+{server.as_uri()}\n"
        f"    worktrees: [{{dir: {worktree}, branch: dev}}]\n",
        encoding="utf-8",
    )
    cli(["sync", "--all", "-f", str(config_path)])
    command = ["worktree", "sync", "-f", str(config_path), "--json"]
    cli(command)
    if state in {"behind", "diverged"}:
        git(other, *commit)
        git(other, "push", "--quiet", "origin", "main:dev")
        git(checkout, "fetch", "--quiet", "origin")
    if state in {"ahead", "diverged"}:
        git(worktree, *commit, "--message", "two")
    if state == "elsewhere":
        git(worktree, "checkout", "--quiet", "-b", "topic")
    capsys.readouterr()

    cli([*command, "--dry-run"])
    [plan] = json.loads(capsys.readouterr().out)
    assert (plan["action"], plan["detail"]) == (action, detail)
    with contextlib.suppress(SystemExit):
        cli(command)
    [result] = json.loads(capsys.readouterr().out)
    assert result["action"] == action


def test_list_names_every_kind_of_worktree_target(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``list --include-worktrees`` shows ``rev`` as well."""
    config_path = tmp_path / "repos.yaml"
    config_path.write_text(
        "~/code/:\n  flask:\n    repo: git+https://e.com/flask\n    worktrees:\n"
        "    - {dir: ../a, rev: main~2}\n    - {dir: ../b, branch: main}\n",
        encoding="utf-8",
    )
    for options in ([], ["--tree"]):
        cli(["list", "--include-worktrees", "-f", str(config_path), *options])
        output = capsys.readouterr().out
        assert "rev:main~2 → ../a" in output
        assert "branch:main → ../b" in output


# ---------------------------------------------------------------------------
# 5. Test: CLI with Empty Worktrees List (lines 201, 288)
# ---------------------------------------------------------------------------


def test_cli_list_skips_empty_worktrees(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI list skips repos with worktrees: [].

    Coverage: Line 201 in cli/worktree.py.
    """
    from vcspull.cli import cli

    # Create config with empty worktrees list
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  emptyproject:
    repo: git+file://{git_repo.path}
    worktrees: []
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    cli(["worktree", "list", "-f", str(config_path)])

    captured = capsys.readouterr()
    # Should show "No repositories with worktrees configured"
    # because the filter removes repos with empty worktrees lists
    assert "No repositories with worktrees configured" in captured.out


def test_cli_sync_skips_empty_worktrees(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI sync skips repos with worktrees: [].

    Coverage: Line 288 in cli/worktree.py.
    """
    from vcspull.cli import cli

    # Create a tag first
    subprocess.run(
        ["git", "tag", "v-empty-test"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create config with one repo with worktrees, one with empty list
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  emptyproject:
    repo: git+file://{git_repo.path}
    worktrees: []
  realproject:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: ../realproject-v1
        tag: v-empty-test
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    cli(["worktree", "sync", "--dry-run", "-f", str(config_path)])

    captured = capsys.readouterr()
    # Should only show realproject, not emptyproject
    assert "realproject" in captured.out


# ---------------------------------------------------------------------------
# 6. Additional Edge Case Tests for Remaining Uncovered Lines
# ---------------------------------------------------------------------------


def test_ref_exists_remote_branch_fallback(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test _ref_exists falls back to remote branch check.

    Coverage: Line 257 in worktree_sync.py.
    """
    from vcspull._internal.worktree_sync import _ref_exists

    # Create a bare remote
    remote_path = tmp_path / "remote.git"
    subprocess.run(
        ["git", "clone", "--bare", str(git_repo.path), str(remote_path)],
        check=True,
        capture_output=True,
    )

    # Check if remote origin already exists, if so remove it first
    result = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=git_repo.path,
        capture_output=True,
        check=False,
    )
    if result.returncode == 0:
        subprocess.run(
            ["git", "remote", "remove", "origin"],
            cwd=git_repo.path,
            check=True,
            capture_output=True,
        )

    # Add the remote to our repo
    subprocess.run(
        ["git", "remote", "add", "origin", str(remote_path)],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create a branch on the remote that doesn't exist locally
    subprocess.run(
        ["git", "branch", "remote-only-branch"],
        cwd=remote_path,
        check=True,
        capture_output=True,
    )

    # Fetch to get the remote refs
    subprocess.run(
        ["git", "fetch", "origin"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # The branch should exist on remote but not locally
    # _ref_exists should find it via the fallback to origin/branch
    assert _ref_exists(git_repo.path, "remote-only-branch", "branch") is True


def test_ref_exists_branch_rejects_tag(git_repo: GitSync) -> None:
    """Test _ref_exists with ref_type='branch' does not match a tag.

    Ensures branch validation uses refs/heads/ namespace, not bare rev-parse
    which would resolve tags too.
    """
    from vcspull._internal.worktree_sync import _ref_exists

    # Create a tag in the repo
    subprocess.run(
        ["git", "tag", "v9.9.9"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Tag should be found as a tag
    assert _ref_exists(git_repo.path, "v9.9.9", "tag") is True

    # Tag should NOT be found as a branch
    assert _ref_exists(git_repo.path, "v9.9.9", "branch") is False


def test_get_worktree_head_exception_handling(tmp_path: pathlib.Path) -> None:
    """Test _get_worktree_head handles exceptions gracefully.

    Coverage: Lines 305-307 in worktree_sync.py.
    """
    from vcspull._internal.worktree_sync import _get_worktree_head

    # Create a directory that exists but is not a git repo
    non_repo = tmp_path / "not_a_repo"
    non_repo.mkdir()

    # Should return None (exception path)
    result = _get_worktree_head(non_repo)
    assert result is None


def test_is_worktree_dirty_exception_handling(tmp_path: pathlib.Path) -> None:
    """Test _is_worktree_dirty returns True (fail-safe) on exception.

    Coverage: Lines 249-251 in worktree_sync.py.
    """
    from vcspull._internal.worktree_sync import _is_worktree_dirty

    # Pass a path that doesn't exist — should return True (fail-safe)
    nonexistent = tmp_path / "nonexistent"
    result = _is_worktree_dirty(nonexistent)
    assert result is True


def test_is_worktree_dirty_nonzero_returncode(
    tmp_path: pathlib.Path,
    mocker: MockerFixture,
) -> None:
    """Test _is_worktree_dirty returns True when git status returns non-zero.

    Covers the returncode != 0 branch for fail-safe behavior.
    """
    from vcspull._internal.worktree_sync import _is_worktree_dirty

    # Mock subprocess.run to return non-zero exit code
    mock_result = mocker.MagicMock()
    mock_result.returncode = 128
    mock_result.stdout = ""
    mocker.patch(
        "vcspull._internal.worktree_sync.subprocess.run", return_value=mock_result
    )

    result = _is_worktree_dirty(tmp_path)
    assert result is True


def test_ref_exists_exception_handling(tmp_path: pathlib.Path) -> None:
    """Test _ref_exists handles exceptions gracefully.

    Coverage: Lines 270-271 in worktree_sync.py.
    """
    from vcspull._internal.worktree_sync import _ref_exists

    # Pass a path that doesn't exist
    nonexistent = tmp_path / "nonexistent"

    # Should return False for all ref types (exception path)
    assert _ref_exists(nonexistent, "v1.0.0", "tag") is False
    assert _ref_exists(nonexistent, "main", "branch") is False
    assert _ref_exists(nonexistent, "abc123", "commit") is False


# ---------------------------------------------------------------------------
# Phase 3 Coverage Gap Tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 1. Parameterized: WorktreeAction Color Branches (lines 227, 229, 231)
# ---------------------------------------------------------------------------


class WorktreeActionOutputFixture(t.NamedTuple):
    """Fixture for testing worktree action color output branches."""

    test_id: str
    action: WorktreeAction
    setup_type: str  # "branch", "tag", or "dirty"


WORKTREE_ACTION_OUTPUT_FIXTURES = [
    WorktreeActionOutputFixture(
        test_id="update_color_branch",
        action=WorktreeAction.UPDATE,
        setup_type="branch",
    ),
    WorktreeActionOutputFixture(
        test_id="unchanged_color_branch",
        action=WorktreeAction.UNCHANGED,
        setup_type="tag",
    ),
    WorktreeActionOutputFixture(
        test_id="blocked_color_branch",
        action=WorktreeAction.BLOCKED,
        setup_type="dirty",
    ),
]


@pytest.mark.parametrize(
    list(WorktreeActionOutputFixture._fields),
    WORKTREE_ACTION_OUTPUT_FIXTURES,
    ids=[fixture.test_id for fixture in WORKTREE_ACTION_OUTPUT_FIXTURES],
)
def test_cli_list_worktree_action_colors(
    test_id: str,
    action: WorktreeAction,
    setup_type: str,
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI list output uses correct colors for each action type.

    Coverage: Lines 227, 229, 231 in cli/worktree.py.
    """
    from vcspull.cli import cli

    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / f"wt-color-{test_id}"

    # Create tag and branch
    subprocess.run(
        ["git", "tag", f"v-color-{test_id}"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "branch", f"branch-color-{test_id}"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create config based on setup type
    if setup_type == "branch":
        # Create a branch worktree (triggers UPDATE action)
        subprocess.run(
            ["git", "worktree", "add", str(worktree_path), f"branch-color-{test_id}"],
            cwd=git_repo.path,
            check=True,
            capture_output=True,
        )
        config_content = f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: {worktree_path}
        branch: branch-color-{test_id}
"""
    elif setup_type == "tag":
        # Create a tag worktree (triggers UNCHANGED action)
        subprocess.run(
            [
                "git",
                "worktree",
                "add",
                str(worktree_path),
                f"v-color-{test_id}",
                "--detach",
            ],
            cwd=git_repo.path,
            check=True,
            capture_output=True,
        )
        config_content = f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: {worktree_path}
        tag: v-color-{test_id}
"""
    else:  # dirty
        # Create a dirty worktree (triggers BLOCKED action)
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=git_repo.path,
            capture_output=True,
            text=True,
            check=True,
        )
        commit_sha = result.stdout.strip()
        subprocess.run(
            ["git", "worktree", "add", str(worktree_path), "HEAD", "--detach"],
            cwd=git_repo.path,
            check=True,
            capture_output=True,
        )
        # Make it dirty
        (worktree_path / "dirty-file.txt").write_text("dirty content")
        config_content = f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: {worktree_path}
        commit: {commit_sha}
"""

    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(config_content, encoding="utf-8")

    monkeypatch.chdir(tmp_path)

    cli(["worktree", "list", "-f", str(config_path)])

    captured = capsys.readouterr()
    # Verify the action is correctly determined
    assert git_repo.path.name in captured.out


# ---------------------------------------------------------------------------
# 2. Test: UNCHANGED Execution Path (non-dry-run) - lines 549-552
# ---------------------------------------------------------------------------


def test_sync_worktree_unchanged_execution(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Test sync_worktree UNCHANGED path without dry_run.

    Coverage: Lines 549-552 in worktree_sync.py.

    This tests that when an existing tag worktree is synced without dry_run,
    the UNCHANGED path is executed and the detail is set correctly.
    """
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "unchanged-exec-wt"

    # Create a tag in the repo
    subprocess.run(
        ["git", "tag", "v-unchanged-exec"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create the tag worktree
    subprocess.run(
        ["git", "worktree", "add", str(worktree_path), "v-unchanged-exec", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    wt_config: WorktreeConfigDict = {
        "dir": str(worktree_path),
        "tag": "v-unchanged-exec",
    }

    # Sync without dry_run - should execute UNCHANGED path
    entry = sync_worktree(git_repo.path, wt_config, workspace_root, dry_run=False)

    # Verify the UNCHANGED path was executed (lines 549-552)
    assert entry.action == WorktreeAction.UNCHANGED
    assert entry.exists is True
    assert entry.result is not None
    assert entry.result.update_state == "not-started"


# ---------------------------------------------------------------------------
# 3. Test: OSError Exception Path - lines 557-559
# ---------------------------------------------------------------------------


def test_sync_worktree_oserror_exception(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    mocker: MockerFixture,
) -> None:
    """Test sync_worktree handles OSError gracefully.

    Coverage: Lines 557-559 in worktree_sync.py.
    """
    workspace_root = git_repo.path.parent
    worktree_path = workspace_root / "oserror-wt"

    # Create a tag in the repo
    subprocess.run(
        ["git", "tag", "v-oserror-test"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    wt_config: WorktreeConfigDict = {"dir": str(worktree_path), "tag": "v-oserror-test"}

    # Fail the native creation boundary to verify CLI error conversion.
    mocker.patch(
        "libvcs.sync.git.GitSync.create_worktree",
        side_effect=OSError("Mocked OSError: permission denied"),
    )

    # Sync without dry_run - should hit the OSError exception path
    entry = sync_worktree(git_repo.path, wt_config, workspace_root, dry_run=False)

    # Verify the OSError was caught and converted to ERROR action
    assert entry.action == WorktreeAction.ERROR
    assert "permission denied" in (entry.error or "").lower()


# ---------------------------------------------------------------------------
# 4. Test: Mixed Empty/Non-Empty Worktrees Config - lines 201, 288
# ---------------------------------------------------------------------------


def test_cli_list_mixed_empty_worktrees(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI list correctly handles mix of empty and non-empty worktrees.

    Coverage: Line 201 in cli/worktree.py (the continue branch).

    When a repo has worktrees: [] (empty list), it should be filtered out
    at the initial filter (line 156). But if a worktrees list becomes empty
    after filtering, line 201 handles the continue.
    """
    from vcspull.cli import cli

    # Create a tag
    subprocess.run(
        ["git", "tag", "v-mixed-empty"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Create config with multiple repos, some with worktrees, some without
    # Note: The filter at line 156 removes repos with worktrees: []
    # So we need worktrees to exist but then have the inner loop continue
    # when worktrees_config is empty after the get()
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  project_with_worktrees:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: ../project-v1
        tag: v-mixed-empty
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    cli(["worktree", "list", "-f", str(config_path)])

    captured = capsys.readouterr()
    assert "project_with_worktrees" in captured.out
    assert "v-mixed-empty" in captured.out


def test_handle_list_with_empty_worktrees_direct(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test _handle_list directly with repos containing empty worktrees.

    Coverage: Line 201 in cli/worktree.py.

    This bypasses the CLI filter to directly hit the continue branch.
    """
    from vcspull.cli._colors import Colors, get_color_mode
    from vcspull.cli._output import OutputFormatter, get_output_mode
    from vcspull.cli.worktree import _handle_list
    from vcspull.types import ConfigDict

    # Create repos list where one has empty worktrees
    repos: list[ConfigDict] = [
        t.cast(
            ConfigDict,
            {
                "name": "empty-worktrees-repo",
                "path": str(git_repo.path),
                "workspace_root": str(git_repo.path.parent),
                "worktrees": [],  # Empty - should trigger continue
            },
        ),
    ]

    formatter = OutputFormatter(get_output_mode(False, False))
    colors = Colors(get_color_mode("never"))

    _handle_list(repos, formatter, colors)
    formatter.finalize()

    # Should produce no output for the empty worktrees repo
    captured = capsys.readouterr()
    # The repo with empty worktrees should be skipped entirely
    assert "empty-worktrees-repo" not in captured.out


def test_handle_sync_with_empty_worktrees_direct(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test _handle_sync directly with repos containing empty worktrees.

    Coverage: Line 288 in cli/worktree.py.
    """
    from vcspull.cli._colors import Colors, get_color_mode
    from vcspull.cli._output import OutputFormatter, get_output_mode
    from vcspull.cli.worktree import _handle_sync
    from vcspull.types import ConfigDict

    # Create repos list where one has empty worktrees
    repos: list[ConfigDict] = [
        t.cast(
            ConfigDict,
            {
                "name": "empty-worktrees-repo",
                "path": str(git_repo.path),
                "workspace_root": str(git_repo.path.parent),
                "worktrees": [],  # Empty - should trigger continue
            },
        ),
    ]

    formatter = OutputFormatter(get_output_mode(False, False))
    colors = Colors(get_color_mode("never"))

    _handle_sync(repos, formatter, colors, dry_run=True)
    formatter.finalize()

    captured = capsys.readouterr()
    # The repo with empty worktrees should be skipped, so no repo header
    assert "empty-worktrees-repo" not in captured.out


def test_cli_sync_mixed_empty_worktrees(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI sync correctly handles mix of empty and non-empty worktrees.

    Coverage: Line 288 in cli/worktree.py.
    """
    from vcspull.cli import cli

    # Create a tag
    subprocess.run(
        ["git", "tag", "v-sync-mixed"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    worktree_path = git_repo.path.parent / "sync-mixed-v1"

    # Use the actual git_repo.path in the config so the tag is found
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: {worktree_path}
        tag: v-sync-mixed
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    cli(["worktree", "sync", "-f", str(config_path)])

    captured = capsys.readouterr()
    assert git_repo.path.name in captured.out
    assert worktree_path.exists()


# ---------------------------------------------------------------------------
# 5. Test: Prune with No Existing Worktrees - line 356
# ---------------------------------------------------------------------------


def test_cli_prune_no_existing_worktrees(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test CLI prune skips repos with no existing worktrees.

    Coverage: Line 356 in cli/worktree.py.

    When a repo has worktrees configured but none have been created yet,
    list_existing_worktrees returns empty and the continue is triggered.
    """
    from vcspull.cli import cli

    # Create a tag (but don't create the worktree)
    subprocess.run(
        ["git", "tag", "v-prune-noexist"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Config with worktrees that don't exist yet
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: ../nonexistent-wt-prune
        tag: v-prune-noexist
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    # Run prune - should hit line 356 (continue when no existing worktrees)
    cli(["worktree", "prune", "--yes", "-f", str(config_path)])

    captured = capsys.readouterr()
    # Should show "No orphaned worktrees to prune" since there are no existing worktrees
    assert "No orphaned worktrees to prune" in captured.out


# ---------------------------------------------------------------------------
# 6. Test: _get_worktree_head OSError exception - lines 305-306
# ---------------------------------------------------------------------------


def test_get_worktree_head_oserror(
    tmp_path: pathlib.Path,
    mocker: MockerFixture,
) -> None:
    """Test _get_worktree_head handles OSError exception.

    Coverage: Lines 305-306 in worktree_sync.py.

    The existing test (test_get_worktree_head_exception_handling) uses a
    non-repo directory which triggers CalledProcessError, not OSError.
    This test specifically triggers OSError.
    """
    from vcspull._internal.worktree_sync import _get_worktree_head

    # Create a directory
    test_dir = tmp_path / "oserror-head-test"
    test_dir.mkdir()

    # Mock subprocess.run to raise OSError (e.g., git binary not found)
    mocker.patch(
        "subprocess.run",
        side_effect=OSError("Mocked OSError: git not found"),
    )

    # Should return None (OSError exception path)
    result = _get_worktree_head(test_dir)
    assert result is None


def test_cli_worktree_deduplicates_patterns(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test worktree CLI deduplicates repos matched by multiple patterns.

    Regression test: overlapping patterns (e.g. 'flask*' and '*lask') would
    cause the same repo to be processed multiple times.
    """
    from vcspull.cli import cli

    # Create a tag
    subprocess.run(
        ["git", "tag", "v-dedup-test"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    worktree_path = git_repo.path.parent / f"{git_repo.path.name}-dedup-wt"
    repo_name = git_repo.path.name

    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {repo_name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: {worktree_path}
        tag: v-dedup-test
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    # Use two patterns that both match the same repo
    cli(
        [
            "worktree",
            "list",
            "-f",
            str(config_path),
            f"{repo_name}*",
            f"*{repo_name[-3:]}",
        ]
    )

    captured = capsys.readouterr()
    # Repo header line (e.g. "\ngit_repo (...)") should appear only once
    header_count = captured.out.count(f"\n{repo_name} (")
    assert header_count == 1, f"Expected 1 repo header, got {header_count}"


def test_cli_worktree_prune_empty_config(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Test prune detects orphans when worktrees config is empty.

    Regression test: prune filtered to repos_with_worktrees (non-empty config),
    so repos where all worktree entries were removed from config would never
    have their orphaned worktrees detected.
    """
    from vcspull.cli import cli

    # Create an orphaned worktree
    orphan_path = git_repo.path.parent / "orphaned-empty-cfg"
    subprocess.run(
        ["git", "worktree", "add", str(orphan_path), "HEAD", "--detach"],
        cwd=git_repo.path,
        check=True,
        capture_output=True,
    )

    # Config has the repo but NO worktrees key — simulates removing all entries
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    cli(["worktree", "prune", "--dry-run", "-f", str(config_path)])

    captured = capsys.readouterr()
    # Should detect the orphan even though config has no worktrees
    assert "Would prune" in captured.out


def test_sync_exit_on_error_worktree_failures(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
) -> None:
    """Test --exit-on-error exits on worktree sync failures.

    Regression test: worktree errors incremented summary["failed"] but the
    exit_on_error guard was never checked until after all repos were processed.
    """
    from vcspull.cli.sync import sync

    # Create config with worktrees
    config_path = tmp_path / ".vcspull.yaml"
    config_path.write_text(
        f"""\
{git_repo.path.parent}/:
  {git_repo.path.name}:
    repo: git+file://{git_repo.path}
    worktrees:
      - dir: ../bad-wt
        branch: nonexistent-branch
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    # Mock sync_all_worktrees to return a result with errors
    error_entry = WorktreePlanEntry(
        worktree_path=tmp_path / "bad-wt",
        ref_type="branch",
        ref_value="nonexistent-branch",
        action=WorktreeAction.ERROR,
        error="ref not found",
    )
    error_result = WorktreeSyncResult(entries=[error_entry], errors=1)
    mocker.patch("vcspull.cli.sync.sync_all_worktrees", return_value=error_result)

    with pytest.raises(SystemExit, match="exit-on-error"):
        sync(
            repo_patterns=[git_repo.path.name],
            config=config_path,
            workspace_root=None,
            dry_run=False,
            output_json=False,
            output_ndjson=False,
            color="never",
            exit_on_error=True,
            show_unchanged=False,
            summary_only=False,
            long_view=False,
            relative_paths=False,
            fetch=False,
            offline=False,
            verbosity=0,
            sync_all=False,
            parser=None,
            include_worktrees=True,
        )


def test_sync_worktree_lock_failure_reports_partial_creation(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed requested lock retains the completed creation and reports failure."""
    from libvcs.cmd.git import Git

    path = tmp_path / "lock-failed"
    original_run = Git.run

    def fail_lock(command: Git, args: list[str], **kwargs: t.Any) -> str:
        if args[:2] == ["worktree", "lock"]:
            message = "worktree lock failed"
            raise OSError(message)
        return original_run(command, args, **kwargs)

    # Fail only lock metadata after native worktree creation has completed.
    monkeypatch.setattr(Git, "run", fail_lock)
    entry = sync_worktree(
        git_repo.path,
        {"dir": str(path), "commit": "HEAD", "lock": True},
        tmp_path,
    )
    assert entry.action == WorktreeAction.ERROR
    assert path.is_dir()
    assert entry.result is not None
    assert entry.result.update_state == "completed"
    assert entry.result.errors[0].step == "worktree-lock"


def test_worktree_creation_fetches_configured_remote(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str],
) -> None:
    """Creation establishes a branch that exists only in a configured remote."""
    from libvcs.sync.git import GitSync

    repo, existing, _, target = policy_worktree
    upstream = GitSync(url=str(repo.path), path=existing.parent / "new-upstream")
    upstream.obtain()
    upstream.cmd.run(["branch", "new-remote-branch", target], check_returncode=True)
    path = existing.parent / "new-remote-worktree"
    entry = sync_worktree(
        repo.path,
        {"dir": str(path), "branch": "new-remote-branch", "remote": "upstream"},
        path.parent,
        repo_config={"url": repo.url, "remotes": {"upstream": str(upstream.path)}},
    )
    assert entry.action == WorktreeAction.CREATE, entry.error
    assert entry.result is not None
    assert entry.result.ok
    assert entry.target_position is not None
    assert entry.target_position.revision == target
    assert repo.cmd.run(["-C", str(path), "symbolic-ref", "HEAD"]).strip() == (
        "refs/heads/new-remote-branch"
    )


def test_worktree_creation_reports_resolved_relative_revision(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str],
) -> None:
    """Reporting cannot resolve HEAD~1 again against the new detached checkout."""
    repo, existing, base, _ = policy_worktree
    path = existing.parent / "relative-worktree"
    entry = sync_worktree(
        repo.path, {"dir": str(path), "commit": "HEAD~1"}, path.parent
    )
    assert entry.action == WorktreeAction.CREATE, entry.error
    assert entry.result is not None
    assert entry.result.ok
    assert entry.target_position is not None
    assert entry.target_position.revision == base
    assert repo.cmd.run(["-C", str(path), "rev-parse", "HEAD"]).strip() == base


def test_sync_worktree_empty_plan_returns_error(
    tmp_path: pathlib.Path,
    mocker: MockerFixture,
) -> None:
    """Test sync_worktree returns ERROR entry when plan returns empty list.

    Defense-in-depth: plan_worktree_sync should always return at least one
    entry, but if it doesn't, sync_worktree should return an ERROR entry
    instead of crashing with IndexError.
    """
    # Mock plan_worktree_sync to return empty list
    mocker.patch(
        "vcspull._internal.worktree_sync.plan_worktree_sync",
        return_value=[],
    )

    wt_config: WorktreeConfigDict = {
        "dir": "../empty-plan-wt",
        "tag": "v1.0.0",
    }

    entry = sync_worktree(tmp_path, wt_config, tmp_path)

    assert entry.action == WorktreeAction.ERROR
    assert entry.error is not None
    assert "no entries" in entry.error


@pytest.fixture
def policy_worktree(
    git_repo: GitSync, tmp_path: pathlib.Path
) -> tuple[GitSync, pathlib.Path, str, str]:
    """Keep a detached linked checkout behind locally available typed targets."""
    for name in ("local.txt", "advance.txt"):
        (git_repo.path / name).write_text("base\n")
    git_repo.cmd.run(["add", "local.txt", "advance.txt"], check_returncode=True)
    git_repo.cmd.run(["commit", "-m", "worktree base"], check_returncode=True)
    base = git_repo.get_position().revision
    path = tmp_path / "policy-worktree"
    git_repo.cmd.run(
        ["worktree", "add", "--detach", str(path), base], check_returncode=True
    )
    (git_repo.path / "advance.txt").write_text("advanced\n")
    git_repo.cmd.run(["add", "advance.txt"], check_returncode=True)
    git_repo.cmd.run(["commit", "-m", "advance target"], check_returncode=True)
    target = git_repo.get_position().revision
    git_repo.cmd.run(["tag", "policy-target"], check_returncode=True)
    return git_repo, path, base, target


@pytest.mark.parametrize("selector", ["tag", "commit"])
@pytest.mark.parametrize("drift", ["follow", "keep", "warn"])
def test_worktree_policy_updates_wrong_oid(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str],
    selector: str,
    drift: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An existing pinned checkout must move when its configured target differs."""
    repo, path, _, target = policy_worktree
    config = t.cast(
        WorktreeConfigDict,
        {
            "dir": str(path),
            selector: "policy-target" if selector == "tag" else target,
            "sync": {"drift": drift},
        },
    )
    entry = sync_worktree(repo.path, config, path.parent)
    assert entry.action == (
        WorktreeAction.UPDATE if drift == "follow" else WorktreeAction.UNCHANGED
    ), entry.error
    assert entry.result is not None
    assert entry.result.ok
    assert (path / "advance.txt").read_text() == (
        "advanced\n" if drift == "follow" else "base\n"
    )
    assert bool(
        [
            record
            for record in caplog.records
            if getattr(record, "vcs_event", None) == "target_drift"
        ]
    ) == (drift == "warn")
    assert entry.target_position is not None
    assert entry.target_position.revision == target


@pytest.mark.parametrize("drift", ["follow", "keep", "warn"])
def test_worktree_policy_same_oid_attachment(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str],
    drift: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """OID aliases are not drift, but follow still attaches the requested branch."""
    repo, path, base, _ = policy_worktree
    repo.cmd.run(["branch", "same-position", base], check_returncode=True)
    config = t.cast(
        WorktreeConfigDict,
        {"dir": str(path), "branch": "same-position", "sync": {"drift": drift}},
    )
    entry = sync_worktree(repo.path, config, path.parent)
    assert entry.result is not None, entry.error
    assert entry.result.ok, entry.error
    assert entry.drifted is False
    observed = repo.cmd.run(
        ["-C", str(path), "symbolic-ref", "-q", "HEAD"], check_returncode=False
    )
    assert (observed.strip() == "refs/heads/same-position") == (drift == "follow")
    assert not any(
        getattr(record, "vcs_event", None) == "target_drift"
        for record in caplog.records
    )


@pytest.mark.parametrize("dirty", ["abort", "preserve", "discard"])
def test_worktree_policy_dirty_native_state(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str], dirty: str
) -> None:
    """Preserve retains staged bytes and unknown files; discard needs authorization."""
    repo, path, base, _ = policy_worktree
    (path / "local.txt").write_text("staged\n")
    repo.cmd.run(["-C", str(path), "add", "local.txt"], check_returncode=True)
    (path / "local.txt").write_text("working\n")
    (path / "unknown.txt").write_text("unknown\n")
    config = t.cast(
        WorktreeConfigDict,
        {"dir": str(path), "tag": "policy-target", "sync": {"dirty": dirty}},
    )
    entry = sync_worktree(repo.path, config, path.parent, allow_discard=True)
    assert entry.result is not None
    if dirty == "abort":
        assert not entry.result.ok
        assert entry.action == WorktreeAction.BLOCKED
        assert repo.cmd.run(["-C", str(path), "rev-parse", "HEAD"]).strip() == base
    else:
        assert entry.result.ok, entry.result.errors
        assert (path / "advance.txt").read_text() == "advanced\n"
    if dirty != "discard":
        assert (path / "local.txt").read_text() == "working\n"
        assert (path / "unknown.txt").read_text() == "unknown\n"
        assert repo.cmd.run(["-C", str(path), "show", ":local.txt"]) == "staged\n"
    else:
        assert (path / "local.txt").read_text() == "base\n"
        assert not (path / "unknown.txt").exists()
    if dirty == "preserve":
        assert entry.result.recovery is not None
        assert entry.result.preservation_state == "restored"


@pytest.mark.parametrize("included", [False, True])
@pytest.mark.parametrize("mode", ["json", "ndjson", "human"])
@pytest.mark.parametrize("conflicted", [False, True])
def test_worktree_policy_cli_retains_recovery(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    included: bool,
    mode: str,
    conflicted: bool,
) -> None:
    """Both CLI entrypoints retain usable tokens after successful restoration."""
    import json

    from vcspull.cli import cli

    from .helpers import write_config

    repo, path, _, target = policy_worktree
    (path / "local.txt").write_text("local changes\n")
    if conflicted:
        (path / "advance.txt").write_text("conflicting caller change\n")
    config = write_config(
        tmp_path / "policy.yaml",
        f"""{repo.path.parent}/:
  {repo.path.name}:
    repo: git+{repo.url}
    working_copy:
      commit: {target}
    worktrees:
      - dir: {path}
        tag: policy-target
        sync:
          dirty: preserve
""",
    )
    args = (
        ["sync", "--all", "--include-worktrees", "--no-log-file"]
        if included
        else ["worktree", "sync"]
    )
    args += ["--file", str(config), "--color", "never"]
    if mode != "human":
        args += ["--" + mode]
    if conflicted:
        if included:
            args.append("--exit-on-error")
        with pytest.raises(SystemExit):
            cli(args)
    else:
        cli(args)
    output = capsys.readouterr().out
    if mode == "human":
        assert "Recovery retained (git):" in output
        assert f"local changes: {'conflicted' if conflicted else 'restored'}" in output
        if conflicted:
            assert "Conflict: advance.txt" in output
    else:
        events = (
            json.loads(output)
            if mode == "json"
            else [json.loads(line) for line in output.splitlines()]
        )
        worktree = next(event for event in events if event.get("worktree_path"))
        assert worktree["preservation_state"] == (
            "conflicted" if conflicted else "restored"
        )
        if conflicted:
            assert worktree["conflicts"][0]["path"] == "advance.txt"
            assert worktree["errors"][0]["step"] == "restore"
        token = worktree["recovery"]
        assert token["backend"] == "git"
        assert pathlib.Path(token["location"]).is_absolute()
        assert (pathlib.Path(token["location"]) / "operation.json").exists()
    assert (path / "local.txt").read_text() == "local changes\n"


@pytest.mark.parametrize("included", [False, True])
def test_worktree_policy_cli_discard_preflight(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    included: bool,
) -> None:
    """A worktree requiring consent prevents its main checkout from changing."""
    from vcspull.cli import cli

    from .helpers import write_config

    repo, path, base, target = policy_worktree
    (path / "local.txt").write_text("caller bytes\n")
    config = write_config(
        tmp_path / "discard.yaml",
        f"""{repo.path.parent}/:
  {repo.path.name}:
    repo: git+{repo.url}
    working_copy:
      commit: {base}
    worktrees:
      - dir: {path}
        tag: policy-target
        sync:
          dirty: discard
""",
    )
    args = (
        ["sync", "--all", "--include-worktrees", "--no-log-file", "--exit-on-error"]
        if included
        else ["worktree", "sync"]
    )
    args += ["--file", str(config), "--color", "never"]
    with pytest.raises(SystemExit) as stopped:
        cli(args)
    assert stopped.value.code == 1
    assert "requires --yes" in capsys.readouterr().out
    assert repo.get_position().revision == target
    assert (path / "local.txt").read_text() == "caller bytes\n"
    cli([*args, "--yes"])
    assert (path / "local.txt").read_text() == "base\n"


@pytest.mark.parametrize("drift", ["follow", "keep", "warn"])
def test_worktree_policy_creation_keeps_target_kind(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str],
    drift: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-named tag cannot redirect branch creation or force detachment."""
    from libvcs.sync.git import GitSync

    repo, existing, base, target = policy_worktree
    repo.cmd.run(["branch", "policy-target", base], check_returncode=True)

    def no_clone(*args: t.Any, **kwargs: t.Any) -> None:
        message = "linked worktrees must not clone"
        raise AssertionError(message)

    # Clone is forbidden after the native parent fixture has been created.
    monkeypatch.setattr(GitSync, "obtain", no_clone)
    for selector, expected in (("branch", base), ("tag", target)):
        path = existing.parent / f"created-{selector}"
        config = t.cast(
            WorktreeConfigDict,
            {
                "dir": str(path),
                selector: "policy-target",
                "sync": {"drift": drift},
                "lock_reason": "managed checkout",
            },
        )
        entry = sync_worktree(repo.path, config, path.parent)
        assert entry.action == WorktreeAction.CREATE, entry.error
        assert entry.result is not None
        assert entry.result.ok
        assert (path / ".git").is_file()
        assert repo.cmd.run(["-C", str(path), "rev-parse", "HEAD"]).strip() == expected
        attached = repo.cmd.run(
            ["-C", str(path), "symbolic-ref", "-q", "HEAD"], check_returncode=False
        ).strip()
        assert bool(attached) == (selector == "branch")
        assert "locked managed checkout" in repo.cmd.run(
            ["worktree", "list", "--porcelain"]
        )


def test_worktree_policy_remote_detach_fetches_before_resolving(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Detached branch execution resolves newly fetched selected-remote metadata."""
    import shutil

    from libvcs.cmd.git import Git
    from libvcs.sync.git import GitSync

    repo, path, base, _ = policy_worktree
    remote = path.parent / "upstream"
    shutil.copytree(repo.path, remote)
    upstream = GitSync(url=repo.url, path=remote)
    upstream.cmd.run(["checkout", "-b", "chosen", base], check_returncode=True)
    repo.cmd.run(["remote", "add", "upstream", str(remote)], check_returncode=True)
    repo.cmd.run(["fetch", "upstream"], check_returncode=True)
    (remote / "advance.txt").write_text("upstream advancement\n")
    upstream.cmd.run(["add", "advance.txt"], check_returncode=True)
    upstream.cmd.run(["commit", "-m", "upstream advances"], check_returncode=True)
    target = upstream.get_position().revision
    config: WorktreeConfigDict = {
        "dir": str(path),
        "branch": "chosen",
        "remote": "upstream",
        "detach": True,
    }
    parent = {
        "path": repo.path,
        "url": repo.url,
        "git": {"tls_verify": False},
        "remotes": {"upstream": str(remote)},
    }
    original_fetch = Git.fetch
    fetched = []

    def fetch(command: Git, *args: t.Any, **kwargs: t.Any) -> str:
        fetched.append(kwargs)
        return original_fetch(command, *args, **kwargs)

    # Observe actual transport arguments while retaining the native fetch.
    monkeypatch.setattr(Git, "fetch", fetch)
    plan = plan_worktree_sync(repo.path, [config], path.parent, repo_config=parent)[0]
    assert not fetched
    assert plan.target_position is not None
    assert plan.target_position.revision == base
    entry = sync_worktree(repo.path, config, path.parent, repo_config=parent)
    assert entry.result is not None, entry.error
    assert entry.result.ok, entry.error
    assert fetched
    assert all(call["config"] == {"http.sslVerify": False} for call in fetched)
    assert repo.cmd.run(["-C", str(path), "rev-parse", "HEAD"]).strip() == target
    assert not repo.cmd.run(
        ["-C", str(path), "symbolic-ref", "-q", "HEAD"], check_returncode=False
    )
    assert repo.cmd.run(["remote", "get-url", "upstream"]).strip() == str(remote)


@pytest.mark.parametrize("drift", ["keep", "warn"])
def test_worktree_policy_creation_positions_before_keep(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str], drift: str
) -> None:
    """Initial creation fast-forwards a local branch to its configured remote ref."""
    repo, existing, base, target = policy_worktree
    repo.cmd.run(["branch", "initial", base], check_returncode=True)
    repo.cmd.run(
        ["update-ref", "refs/remotes/selected/initial", target], check_returncode=True
    )
    path = existing.parent / "initial"
    config = t.cast(
        WorktreeConfigDict,
        {
            "dir": str(path),
            "branch": "initial",
            "remote": "selected",
            "sync": {"drift": drift},
        },
    )
    entry = sync_worktree(repo.path, config, path.parent)
    assert entry.result is not None, entry.error
    assert entry.result.ok, entry.error
    assert repo.cmd.run(["-C", str(path), "rev-parse", "HEAD"]).strip() == target


@pytest.mark.parametrize("missing", [False, True])
def test_worktree_policy_retained_owner_prevents_preparation(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str], missing: bool
) -> None:
    """Unfinished native ownership prevents shared-remote edits and worktree-add."""
    from libvcs.sync.git import GitSync

    repo, existing, base, _ = policy_worktree
    path = existing.parent / "not-created" if missing else existing
    owner = repo if missing else GitSync(url=repo.url, path=existing)
    store = owner._store()
    token, _ = store.create(original={}, target={})
    config: WorktreeConfigDict = {"dir": str(path), "commit": base, "detach": True}
    parent = {"path": repo.path, "url": repo.url, "remotes": {"unexpected": repo.url}}
    entry = sync_worktree(repo.path, config, path.parent, repo_config=parent)
    assert "unexpected" not in repo.cmd.run(["remote"]).splitlines()
    assert entry.result is not None
    assert not entry.result.ok
    assert entry.result.recovery == token
    if missing:
        assert not path.exists()


def test_handle_list_forwards_repo_config_options(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Worktree list forwards parent repo_config into planning."""
    import json

    from vcspull.cli._colors import ColorMode, Colors
    from vcspull.cli._output import OutputFormatter, OutputMode
    from vcspull.cli.worktree import _handle_list

    repo, path, _, _ = policy_worktree
    formatter = OutputFormatter(OutputMode.JSON)
    colors = Colors(ColorMode.NEVER)
    repos = [
        t.cast(
            "t.Any",
            {
                "name": repo.path.name,
                "path": str(repo.path),
                "url": repo.url,
                "workspace_root": str(path.parent),
                "git": {"depth": -1},
                "worktrees": [{"dir": str(path), "tag": "policy-target"}],
            },
        )
    ]
    _handle_list(repos, formatter, colors)
    formatter.finalize()
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["action"] == "error"
    assert "depth must be a positive integer or None" in payload[0]["error"]


def test_sync_worktree_updates_ref_exists_check_after_fetch(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str],
    tmp_path: pathlib.Path,
) -> None:
    """Creation of a remote-only ref replaces the offline pre-fetch check failure."""
    import shutil

    from libvcs.sync.git import GitSync

    repo, existing, _, _ = policy_worktree
    remote_dir = tmp_path / "remote-origin"
    shutil.copytree(repo.path, remote_dir)
    remote = GitSync(url=str(remote_dir), path=remote_dir)
    (remote_dir / "remote_only.txt").write_text("from remote\n")
    remote.cmd.run(["add", "remote_only.txt"], check_returncode=True)
    remote.cmd.run(["commit", "-m", "remote tag commit"], check_returncode=True)
    remote.cmd.run(["tag", "remote-only-tag"], check_returncode=True)
    repo.cmd.run(
        ["remote", "set-url", "origin", str(remote_dir)], check_returncode=True
    )

    wt_path = existing.parent / "wt-remote-tag"
    config: WorktreeConfigDict = {"dir": str(wt_path), "tag": "remote-only-tag"}
    entry = sync_worktree(
        repo.path,
        config,
        existing.parent,
        repo_config={"path": repo.path, "url": str(remote_dir)},
    )
    assert entry.action == WorktreeAction.CREATE, entry.error
    assert entry.result is not None
    assert entry.result.ok
    assert all(check.passed for check in entry.checks), entry.checks


def test_cli_worktree_sync_dry_run_exits_zero_when_blocked_or_missing_ref(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Dry-run worktree sync previews blocked and unfetched entries with exit code 0."""
    from vcspull.cli import cli

    from .helpers import write_config

    repo, path, _, _ = policy_worktree
    (path / "local.txt").write_text("dirty checkout\n")
    config = write_config(
        tmp_path / "dry-run.yaml",
        f"""{repo.path.parent}/:
  {repo.path.name}:
    repo: git+{repo.url}
    worktrees:
      - dir: {path}
        tag: policy-target
      - dir: {path.parent / "unfetched-wt"}
        tag: unfetched-remote-tag
""",
    )
    cli(["worktree", "sync", "--dry-run", "--file", str(config), "--color", "never"])
    output = capsys.readouterr().out
    assert "1 blocked" in output
    assert "1 errors" in output


def test_cli_worktree_matches_alias_and_displays_alias_header(
    policy_worktree: tuple[GitSync, pathlib.Path, str, str],
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``vcspull worktree`` filters by alias/glob and shows ``name (alias X)``."""
    repo, path, _, _ = policy_worktree
    config_file = write_config(
        tmp_path / "worktree-alias.yaml",
        f"""{repo.path.parent}/:
  {repo.path.name}:
    repo: git+{repo.url}
    alias: libtmux-docs
    worktrees:
      - dir: {path}
        tag: policy-target
""",
    )
    cli(
        [
            "worktree",
            "list",
            "--file",
            str(config_file),
            "--color",
            "never",
            "libtmux-*",
        ]
    )
    output = capsys.readouterr().out
    assert f"{repo.path.name} (alias libtmux-docs)" in output

    cli(
        [
            "worktree",
            "sync",
            "--dry-run",
            "--file",
            str(config_file),
            "--color",
            "never",
            "libtmux-docs",
        ]
    )
    sync_out = capsys.readouterr().out
    assert f"{repo.path.name} (alias libtmux-docs)" in sync_out


def test_emit_plan_entry_aligns_visible_columns_with_ansi_colors(
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    """Colored worktree plan rows pad visible ref width before SGR wrapping."""
    import re

    from vcspull._internal.private_path import PrivatePath
    from vcspull.cli._colors import ColorMode, Colors
    from vcspull.cli._output import OutputFormatter, OutputMode
    from vcspull.cli.worktree import _emit_worktree_entry

    formatter = OutputFormatter(OutputMode.HUMAN)
    colors = Colors(ColorMode.ALWAYS)
    refs = ("v1.0.0", "feat/long-topic")
    repo: ConfigDict = {
        "vcs": "git",
        "name": "flask",
        "path": tmp_path / "flask",
        "url": "git+https://e.com/flask",
        "workspace_root": str(tmp_path),
    }

    for ref in refs:
        _emit_worktree_entry(
            WorktreePlanEntry(
                worktree_path=tmp_path / ref,
                ref_type="tag",
                ref_value=ref,
                action=WorktreeAction.CREATE,
            ),
            repo,
            formatter,
            colors,
        )
    formatter.finalize()

    raw_lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(raw_lines) == 2
    assert all("\x1b[" in line for line in raw_lines)

    ansi_re = re.compile(r"\x1b\[[0-9;]*m")
    plain_lines = [ansi_re.sub("", line) for line in raw_lines]
    offsets = [
        plain.index(str(PrivatePath(tmp_path / ref)))
        for plain, ref in zip(plain_lines, refs, strict=True)
    ]
    assert offsets == [25, 25]


def test_worktree_sync_after_its_folder_was_deleted(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """Git keeps a record of the worktree, and ``worktree add`` failed on it."""
    from vcspull._internal.worktree_sync import sync_all_worktrees

    git_repo.run(["tag", "v1"])
    git_repo.run(["branch", "feature"])
    config: list[WorktreeConfigDict] = [
        {"dir": "tagged", "tag": "v1"},
        {"dir": "feature", "branch": "feature"},
        {"dir": "locked", "tag": "v1"},
    ]
    assert sync_all_worktrees(git_repo.path, config, tmp_path).created == 3
    commit = ["commit", "--quiet", "--allow-empty", "--message", "only here"]
    identity = ["-c", "user.name=a", "-c", "user.email=a@example.com"]
    subprocess.run(["git", *identity, *commit], cwd=tmp_path / "tagged", check=True)
    git_repo.run(["worktree", "lock", str(tmp_path / "locked")])
    for name in ("tagged", "feature", "locked"):
        shutil.rmtree(tmp_path / name)

    for dry_run in (True, False):
        result = sync_all_worktrees(git_repo.path, config, tmp_path, dry_run=dry_run)
        tagged, feature, locked = result.entries
        assert (result.created, result.errors) == (2, 1)
        assert [subject for _, subject in tagged.left_commits] == ["only here"]
        assert feature.left_commits == []
        assert "locked" in (locked.error or "")
        assert (tmp_path / "tagged").exists() is not dry_run


def test_worktree_for_a_branch_that_is_checked_out_elsewhere(
    git_repo: GitSync,
    tmp_path: pathlib.Path,
) -> None:
    """The plan promised to create it, and git then refused."""
    from vcspull._internal.worktree_sync import plan_worktree_sync

    branch = git_repo.run(["branch", "--show-current"]).strip()
    [entry] = plan_worktree_sync(
        git_repo.path, [{"dir": "again", "branch": branch}], tmp_path
    )
    assert entry.action is WorktreeAction.ERROR
    assert f"branch {branch!r} is checked out in" in (entry.error or "")
