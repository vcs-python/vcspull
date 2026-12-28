"""Tests for vcspull add command."""

from __future__ import annotations

import argparse
import builtins
import json
import logging
import os
import pathlib
import re
import subprocess
import textwrap
import typing as t

import pytest
import yaml
from pytest_mock import MockerFixture

from tests.helpers import write_config
from vcspull._internal.config_reader import DuplicateAwareConfigReader
from vcspull._internal.private_path import PrivatePath
from vcspull.cli import add as add_module, cli
from vcspull.cli.add import (
    AddAction,
    _classify_add_action,
    _collapse_ordered_items_to_dict,
    _extract_current_url,
    _OrderedItem,
    _parse_repo_url,
    add_repo,
    create_add_subparser,
    handle_add_command,
)
from vcspull.config import render_config_items

if t.TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch
    from syrupy.assertion import SnapshotAssertion


ConfigData: t.TypeAlias = dict[str, dict[str, dict[str, object]]]


class AddRepoFixture(t.NamedTuple):
    """Fixture for add repo test cases."""

    test_id: str
    name: str
    url: str
    workspace_root: str | None
    path_relative: str | None
    dry_run: bool
    use_default_config: bool
    preexisting_config: ConfigData | None
    expected_in_config: ConfigData
    expected_log_messages: list[str]
    rev: str | None = None
    shallow: bool = False
    depth: int | None = None


def init_git_repo(repo_path: pathlib.Path, remote_url: str | None) -> None:
    """Initialize a git repository with an optional origin remote."""
    repo_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(repo_path)], check=True)
    if remote_url:
        subprocess.run(
            ["git", "-C", str(repo_path), "remote", "add", "origin", remote_url],
            check=True,
        )


ADD_REPO_FIXTURES: list[AddRepoFixture] = [
    AddRepoFixture(
        test_id="simple-add-default-workspace",
        name="myproject",
        url="git+https://github.com/user/myproject.git",
        workspace_root=None,
        path_relative="myproject",
        dry_run=False,
        use_default_config=False,
        preexisting_config=None,
        expected_in_config={
            "~/": {
                "myproject": {"repo": "git+https://github.com/user/myproject.git"},
            },
        },
        expected_log_messages=["Successfully added 'myproject'"],
    ),
    AddRepoFixture(
        test_id="add-with-custom-workspace",
        name="flask",
        url="git+https://github.com/pallets/flask.git",
        workspace_root="~/code/",
        path_relative=None,
        dry_run=False,
        use_default_config=False,
        preexisting_config=None,
        expected_in_config={
            "~/code/": {
                "flask": {"repo": "git+https://github.com/pallets/flask.git"},
            },
        },
        expected_log_messages=["Successfully added 'flask'"],
    ),
    AddRepoFixture(
        test_id="dry-run-no-write",
        name="django",
        url="git+https://github.com/django/django.git",
        workspace_root=None,
        path_relative=None,
        dry_run=True,
        use_default_config=False,
        preexisting_config=None,
        expected_in_config={},  # Nothing written in dry-run
        expected_log_messages=["Would add 'django'"],
    ),
    AddRepoFixture(
        test_id="default-config-created-when-missing",
        name="autoproject",
        url="git+https://github.com/user/autoproject.git",
        workspace_root=None,
        path_relative="autoproject",
        dry_run=False,
        use_default_config=True,
        preexisting_config=None,
        expected_in_config={
            "~/": {
                "autoproject": {
                    "repo": "git+https://github.com/user/autoproject.git",
                },
            },
        },
        expected_log_messages=[
            "No config specified and no default found",
            "Successfully added 'autoproject'",
        ],
    ),
    AddRepoFixture(
        test_id="path-inferrs-workspace-root",
        name="lib",
        url="git+https://github.com/user/lib.git",
        workspace_root=None,
        path_relative="code/lib",
        dry_run=False,
        use_default_config=False,
        preexisting_config=None,
        expected_in_config={
            "~/code/": {
                "lib": {"repo": "git+https://github.com/user/lib.git"},
            },
        },
        expected_log_messages=["Successfully added 'lib'"],
    ),
    AddRepoFixture(
        test_id="normalizes-existing-workspace-label",
        name="extra",
        url="git+https://github.com/user/extra.git",
        workspace_root=None,
        path_relative="extra",
        dry_run=False,
        use_default_config=False,
        preexisting_config={
            "~/code": {
                "existing": {"repo": "git+https://github.com/user/existing.git"},
            },
        },
        expected_in_config={
            "~/code": {
                "existing": {"repo": "git+https://github.com/user/existing.git"},
            },
            "~/": {
                "extra": {"repo": "git+https://github.com/user/extra.git"},
            },
        },
        expected_log_messages=["Successfully added 'extra'"],
    ),
    AddRepoFixture(
        test_id="add-with-pin-rev",
        name="pinnedproject",
        url="git+https://github.com/user/pinnedproject.git",
        workspace_root=None,
        path_relative="pinnedproject",
        dry_run=False,
        use_default_config=False,
        preexisting_config=None,
        expected_in_config={
            "~/": {
                "pinnedproject": {
                    "repo": "git+https://github.com/user/pinnedproject.git",
                    "working_copy": {"rev": "v1.2.3"},
                },
            },
        },
        expected_log_messages=["Successfully added 'pinnedproject'"],
        rev="v1.2.3",
    ),
    AddRepoFixture(
        test_id="add-with-shallow",
        name="shallowproject",
        url="git+https://github.com/user/shallowproject.git",
        workspace_root=None,
        path_relative="shallowproject",
        dry_run=False,
        use_default_config=False,
        preexisting_config=None,
        expected_in_config={
            "~/": {
                "shallowproject": {
                    "repo": "git+https://github.com/user/shallowproject.git",
                    "git": {"depth": 1},
                },
            },
        },
        expected_log_messages=["Successfully added 'shallowproject'"],
        shallow=True,
    ),
    AddRepoFixture(
        test_id="add-with-depth",
        name="depthproject",
        url="git+https://github.com/user/depthproject.git",
        workspace_root=None,
        path_relative="depthproject",
        dry_run=False,
        use_default_config=False,
        preexisting_config=None,
        expected_in_config={
            "~/": {
                "depthproject": {
                    "repo": "git+https://github.com/user/depthproject.git",
                    "git": {"depth": 50},
                },
            },
        },
        expected_log_messages=["Successfully added 'depthproject'"],
        depth=50,
    ),
    AddRepoFixture(
        test_id="add-depth-beats-shallow",
        name="bothproject",
        url="git+https://github.com/user/bothproject.git",
        workspace_root=None,
        path_relative="bothproject",
        dry_run=False,
        use_default_config=False,
        preexisting_config=None,
        expected_in_config={
            "~/": {
                "bothproject": {
                    "repo": "git+https://github.com/user/bothproject.git",
                    "git": {"depth": 5},
                },
            },
        },
        expected_log_messages=["Successfully added 'bothproject'"],
        shallow=True,
        depth=5,
    ),
]


@pytest.mark.parametrize(
    list(AddRepoFixture._fields),
    ADD_REPO_FIXTURES,
    ids=[fixture.test_id for fixture in ADD_REPO_FIXTURES],
)
def test_add_repo(
    test_id: str,
    name: str,
    url: str,
    workspace_root: str | None,
    path_relative: str | None,
    dry_run: bool,
    use_default_config: bool,
    preexisting_config: ConfigData | None,
    expected_in_config: ConfigData,
    expected_log_messages: list[str],
    rev: str | None,
    shallow: bool,
    depth: int | None,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test adding a repository to the config."""
    # Set logging level to capture INFO messages
    import logging

    caplog.set_level(logging.INFO)

    # Set up temp directory as home
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    target_config_file = tmp_path / ".vcspull.yaml"
    config_argument: str | None = (
        None if use_default_config else str(target_config_file)
    )

    if preexisting_config is not None:
        import yaml

        target_config_file.write_text(
            yaml.dump(preexisting_config),
            encoding="utf-8",
        )

    path_argument = str(tmp_path / path_relative) if path_relative else None

    # Run add_repo
    add_repo(
        name=name,
        url=url,
        config_file_path_str=config_argument,
        path=path_argument,
        workspace_root_path=workspace_root,
        dry_run=dry_run,
        rev=rev,
        shallow=shallow,
        depth=depth,
    )

    # Check log messages
    log_output = caplog.text
    for expected_msg in expected_log_messages:
        assert expected_msg in log_output, (
            f"Expected '{expected_msg}' in log output, got: {log_output}"
        )

    # Check config file
    if dry_run:
        # In dry-run mode, config file should not be created
        if len(expected_in_config) == 0 and not use_default_config:
            assert not target_config_file.exists(), (
                "Config file should not be created in dry-run mode"
            )
    # In normal mode, check the config was written correctly
    elif len(expected_in_config) > 0:
        assert target_config_file.exists(), "Config file should be created"

        import yaml

        with target_config_file.open() as f:
            actual_config = yaml.safe_load(f)

        for workspace, repos in expected_in_config.items():
            assert workspace in actual_config, (
                f"Workspace '{workspace}' should be in config"
            )
            for repo_name, repo_data in repos.items():
                assert repo_name in actual_config[workspace], (
                    f"Repo '{repo_name}' should be in workspace '{workspace}'"
                )
                assert actual_config[workspace][repo_name] == repo_data


def test_add_repo_duplicate_warning(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that adding a duplicate repository shows a warning."""
    import logging

    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    repo_path = tmp_path / "myproject"
    repo_path.mkdir()

    # Add repo first time
    add_repo(
        name="myproject",
        url="git+https://github.com/user/myproject.git",
        config_file_path_str=str(config_file),
        path=str(repo_path),
        workspace_root_path=None,
        dry_run=False,
    )

    # Clear logs
    caplog.clear()

    # Try to add again
    add_repo(
        name="myproject",
        url="git+https://github.com/user/myproject-v2.git",
        config_file_path_str=str(config_file),
        path=str(repo_path),
        workspace_root_path=None,
        dry_run=False,
    )

    # Should have warning
    assert "already exists" in caplog.text


def test_add_repo_creates_new_file(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """Test that add_repo creates a new config file if it doesn't exist."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    assert not config_file.exists()

    repo_path = tmp_path / "newrepo"
    repo_path.mkdir()

    add_repo(
        name="newrepo",
        url="git+https://github.com/user/newrepo.git",
        config_file_path_str=str(config_file),
        path=str(repo_path),
        workspace_root_path=None,
        dry_run=False,
    )

    assert config_file.exists()

    import yaml

    with config_file.open() as f:
        config = yaml.safe_load(f)

    assert "~/" in config
    assert "newrepo" in config["~/"]


def test_add_repo_uses_home_symlink_config_without_losing_yaml_suffix(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """Default home config symlinks should still load and save as YAML."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    dotfiles_dir = tmp_path / "dotfiles"
    dotfiles_dir.mkdir()

    real_config = dotfiles_dir / "vcspull-config"
    real_config.write_text("~/code/: {}\n", encoding="utf-8")

    symlink = tmp_path / ".vcspull.yaml"
    symlink.symlink_to(real_config)

    repo_path = tmp_path / "code" / "newrepo"
    repo_path.mkdir(parents=True)

    add_repo(
        name="newrepo",
        url="git+https://github.com/user/newrepo.git",
        config_file_path_str=None,
        path=str(repo_path),
        workspace_root_path="~/code/",
        dry_run=False,
    )

    assert symlink.is_symlink()
    assert symlink.resolve() == real_config.resolve()

    config_text = real_config.read_text(encoding="utf-8")
    assert "newrepo" in config_text
    assert "git+https://github.com/user/newrepo.git" in config_text


def test_add_repo_uses_target_json_format_for_home_symlink(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """Default home symlinks should save using the supported target format."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    dotfiles_dir = tmp_path / "dotfiles"
    dotfiles_dir.mkdir()

    real_config = dotfiles_dir / "vcspull.json"
    real_config.write_text("{}\n", encoding="utf-8")

    symlink = tmp_path / ".vcspull.yaml"
    symlink.symlink_to(real_config)

    repo_path = tmp_path / "code" / "jsonrepo"
    repo_path.mkdir(parents=True)

    add_repo(
        name="jsonrepo",
        url="git+https://github.com/user/jsonrepo.git",
        config_file_path_str=None,
        path=str(repo_path),
        workspace_root_path="~/code/",
        dry_run=False,
    )

    assert symlink.is_symlink()
    assert symlink.resolve() == real_config.resolve()

    data = json.loads(real_config.read_text(encoding="utf-8"))
    assert data["~/code/"]["jsonrepo"]["repo"] == (
        "git+https://github.com/user/jsonrepo.git"
    )


class AddDuplicateMergeFixture(t.NamedTuple):
    """Fixture describing duplicate merge toggles for add_repo."""

    test_id: str
    merge_duplicates: bool
    expected_repo_names: set[str]
    expected_warning: str | None


ADD_DUPLICATE_MERGE_FIXTURES: list[AddDuplicateMergeFixture] = [
    AddDuplicateMergeFixture(
        test_id="merge-on",
        merge_duplicates=True,
        expected_repo_names={"repo1", "repo2", "pytest-docker"},
        expected_warning=None,
    ),
    AddDuplicateMergeFixture(
        test_id="merge-off",
        merge_duplicates=False,
        expected_repo_names={"repo2", "pytest-docker"},
        expected_warning="Duplicate workspace root",
    ),
]


@pytest.mark.parametrize(
    list(AddDuplicateMergeFixture._fields),
    ADD_DUPLICATE_MERGE_FIXTURES,
    ids=[fixture.test_id for fixture in ADD_DUPLICATE_MERGE_FIXTURES],
)
def test_add_repo_duplicate_merge_behavior(
    test_id: str,
    merge_duplicates: bool,
    expected_repo_names: set[str],
    expected_warning: str | None,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
) -> None:
    """Duplicate workspace roots log appropriately based on merge toggle."""
    import yaml

    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(
        textwrap.dedent(
            """\
            ~/study/python/:
              repo1:
                repo: git+https://example.com/repo1.git
            ~/study/python/:
              repo2:
                repo: git+https://example.com/repo2.git
            """,
        ),
        encoding="utf-8",
    )

    add_repo(
        name="pytest-docker",
        url="git+https://github.com/avast/pytest-docker.git",
        config_file_path_str=str(config_file),
        path=str(tmp_path / "study/python/pytest-docker"),
        workspace_root_path="~/study/python/",
        dry_run=False,
        merge_duplicates=merge_duplicates,
    )

    with config_file.open(encoding="utf-8") as fh:
        config_after = yaml.safe_load(fh)

    assert "~/study/python/" in config_after
    repos = config_after["~/study/python/"]
    assert set(repos.keys()) == expected_repo_names

    if expected_warning is not None:
        assert expected_warning in caplog.text

    normalized_log = caplog.text.replace(str(config_file), "<config>")
    normalized_log = re.sub(r"add\.py:\d+", "add.py:<line>", normalized_log)
    snapshot.assert_match({"test_id": test_id, "log": normalized_log})


class PathAddFixture(t.NamedTuple):
    """Fixture describing CLI path-mode add scenarios."""

    test_id: str
    remote_url: str | None
    explicit_url: str | None
    assume_yes: bool
    prompt_response: str | None
    dry_run: bool
    expected_written: bool
    expected_url_kind: str  # "remote" or "explicit"
    override_name: str | None
    expected_warning: str | None
    merge_duplicates: bool
    preexisting_yaml: str | None
    use_relative_repo_path: bool
    workspace_override: str | None
    expected_workspace_label: str
    preserve_config_path_in_log: bool


PATH_ADD_FIXTURES: list[PathAddFixture] = [
    PathAddFixture(
        test_id="path-auto-confirm",
        remote_url="https://github.com/avast/pytest-docker",
        explicit_url=None,
        assume_yes=True,
        prompt_response=None,
        dry_run=False,
        expected_written=True,
        expected_url_kind="remote",
        override_name=None,
        expected_warning=None,
        merge_duplicates=True,
        preexisting_yaml=None,
        use_relative_repo_path=False,
        workspace_override=None,
        expected_workspace_label="~/study/python/",
        preserve_config_path_in_log=False,
    ),
    PathAddFixture(
        test_id="path-interactive-accept",
        remote_url="https://github.com/example/project",
        explicit_url=None,
        assume_yes=False,
        prompt_response="y",
        dry_run=False,
        expected_written=True,
        expected_url_kind="remote",
        override_name="project-alias",
        expected_warning=None,
        merge_duplicates=True,
        preexisting_yaml=None,
        use_relative_repo_path=False,
        workspace_override=None,
        expected_workspace_label="~/study/python/",
        preserve_config_path_in_log=False,
    ),
    PathAddFixture(
        test_id="path-interactive-decline",
        remote_url="https://github.com/example/decline",
        explicit_url=None,
        assume_yes=False,
        prompt_response="n",
        dry_run=False,
        expected_written=False,
        expected_url_kind="remote",
        override_name=None,
        expected_warning=None,
        merge_duplicates=True,
        preexisting_yaml=None,
        use_relative_repo_path=False,
        workspace_override=None,
        expected_workspace_label="~/study/python/",
        preserve_config_path_in_log=False,
    ),
    PathAddFixture(
        test_id="path-no-merge",
        remote_url="https://github.com/example/no-merge",
        explicit_url=None,
        assume_yes=True,
        prompt_response=None,
        dry_run=False,
        expected_written=True,
        expected_url_kind="remote",
        override_name=None,
        expected_warning="Duplicate workspace root",
        merge_duplicates=False,
        preexisting_yaml="""
~/study/python/:
  repo1:
    repo: git+https://example.com/repo1.git
~/study/python/:
  repo2:
    repo: git+https://example.com/repo2.git
""",
        use_relative_repo_path=False,
        workspace_override=None,
        expected_workspace_label="~/study/python/",
        preserve_config_path_in_log=False,
    ),
    PathAddFixture(
        test_id="path-explicit-url",
        remote_url=None,
        explicit_url="https://github.com/manual/source",
        assume_yes=True,
        prompt_response=None,
        dry_run=False,
        expected_written=True,
        expected_url_kind="explicit",
        override_name=None,
        expected_warning=None,
        merge_duplicates=True,
        preexisting_yaml=None,
        use_relative_repo_path=False,
        workspace_override=None,
        expected_workspace_label="~/study/python/",
        preserve_config_path_in_log=False,
    ),
    PathAddFixture(
        test_id="path-relative-derives-workspace",
        remote_url="https://github.com/example/rel",
        explicit_url=None,
        assume_yes=True,
        prompt_response=None,
        dry_run=False,
        expected_written=True,
        expected_url_kind="remote",
        override_name=None,
        expected_warning=None,
        merge_duplicates=True,
        preexisting_yaml=None,
        use_relative_repo_path=True,
        workspace_override=None,
        expected_workspace_label="~/study/python/",
        preserve_config_path_in_log=False,
    ),
    PathAddFixture(
        test_id="path-workspace-override",
        remote_url="https://github.com/example/workspace",
        explicit_url=None,
        assume_yes=True,
        prompt_response=None,
        dry_run=False,
        expected_written=True,
        expected_url_kind="remote",
        override_name=None,
        expected_warning=None,
        merge_duplicates=True,
        preexisting_yaml=None,
        use_relative_repo_path=False,
        workspace_override="~/custom/",
        expected_workspace_label="~/custom/",
        preserve_config_path_in_log=False,
    ),
    PathAddFixture(
        test_id="path-dry-run-shows-tilde-config",
        remote_url="https://github.com/example/tilde",
        explicit_url=None,
        assume_yes=False,
        prompt_response=None,
        dry_run=True,
        expected_written=False,
        expected_url_kind="remote",
        override_name=None,
        expected_warning=None,
        merge_duplicates=True,
        preexisting_yaml=None,
        use_relative_repo_path=False,
        workspace_override=None,
        expected_workspace_label="~/study/python/",
        preserve_config_path_in_log=True,
    ),
    PathAddFixture(
        test_id="path-explicit-dot-workspace",
        remote_url="https://github.com/example/dot",
        explicit_url=None,
        assume_yes=True,
        prompt_response=None,
        dry_run=False,
        expected_written=True,
        expected_url_kind="remote",
        override_name=None,
        expected_warning=None,
        merge_duplicates=True,
        preexisting_yaml=None,
        use_relative_repo_path=False,
        workspace_override="./",
        expected_workspace_label="~/",
        preserve_config_path_in_log=False,
    ),
    PathAddFixture(
        test_id="path-explicit-dot-workspace-no-merge",
        remote_url="https://github.com/example/dot-nomerge",
        explicit_url=None,
        assume_yes=True,
        prompt_response=None,
        dry_run=False,
        expected_written=True,
        expected_url_kind="remote",
        override_name=None,
        expected_warning=None,
        merge_duplicates=False,
        preexisting_yaml=None,
        use_relative_repo_path=False,
        workspace_override="./",
        expected_workspace_label="~/",
        preserve_config_path_in_log=False,
    ),
]


@pytest.mark.parametrize(
    list(PathAddFixture._fields),
    PATH_ADD_FIXTURES,
    ids=[fixture.test_id for fixture in PATH_ADD_FIXTURES],
)
def test_handle_add_command_path_mode(
    test_id: str,
    remote_url: str | None,
    explicit_url: str | None,
    assume_yes: bool,
    prompt_response: str | None,
    dry_run: bool,
    expected_written: bool,
    expected_url_kind: str,
    override_name: str | None,
    expected_warning: str | None,
    merge_duplicates: bool,
    preexisting_yaml: str | None,
    use_relative_repo_path: bool,
    workspace_override: str | None,
    expected_workspace_label: str,
    preserve_config_path_in_log: bool,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
) -> None:
    """CLI path mode prompts and adds repositories appropriately."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    repo_path = tmp_path / "study/python/pytest-docker"
    init_git_repo(repo_path, remote_url)

    config_file = tmp_path / ".vcspull.yaml"

    if preexisting_yaml is not None:
        config_file.write_text(preexisting_yaml, encoding="utf-8")

    expected_input = prompt_response if prompt_response is not None else "y"
    # Mock stdin as a TTY alongside builtins.input so interactive prompts run.
    monkeypatch.setattr(
        "sys.stdin", type("FakeTTY", (), {"isatty": lambda self: True})()
    )
    monkeypatch.setattr("builtins.input", lambda _: expected_input)

    repo_arg: str
    if use_relative_repo_path:
        repo_arg = os.fspath(repo_path.relative_to(tmp_path))
    else:
        repo_arg = str(repo_path)

    repo_name = override_name or repo_path.name

    args = argparse.Namespace(
        repo_path=repo_arg,
        url=explicit_url,
        override_name=override_name,
        config=str(config_file),
        workspace_root_path=workspace_override,
        dry_run=dry_run,
        assume_yes=assume_yes,
        merge_duplicates=merge_duplicates,
    )

    handle_add_command(args)

    log_output = caplog.text
    contracted_path = str(PrivatePath(repo_path))

    assert "Found new repository to import" in log_output
    assert contracted_path in log_output

    normalized_log = log_output.replace(str(config_file), "<config>")
    normalized_log = normalized_log.replace(str(repo_path), "<repo_path>")
    normalized_log = normalized_log.replace(
        f"Aborted import of '{repo_name}' from {PrivatePath(repo_path)!s}",
        f"Aborted import of '{repo_name}' from <repo_path>",
    )
    normalized_log = re.sub(r"add\.py:\d+", "add.py:<line>", normalized_log)
    if preserve_config_path_in_log:
        assert str(PrivatePath(config_file)) in log_output
        snapshot.assert_match(
            {
                "test_id": test_id,
                "log": normalized_log.replace("<config>", "~/.vcspull.yaml"),
            },
        )
    else:
        snapshot.assert_match({"test_id": test_id, "log": normalized_log})

    if dry_run:
        assert "skipped (dry-run)" in log_output

    if assume_yes:
        assert "auto-confirm" in log_output

    if expected_warning is not None:
        assert expected_warning in log_output

    if expected_written:
        import yaml

        assert config_file.exists()
        with config_file.open(encoding="utf-8") as fh:
            config_data = yaml.safe_load(fh)

        workspace = expected_workspace_label
        assert workspace in config_data
        assert repo_name in config_data[workspace]

        repo_entry = config_data[workspace][repo_name]
        expected_url: str
        if expected_url_kind == "explicit" and explicit_url is not None:
            expected_url = (
                explicit_url
                if explicit_url.startswith("git+")
                else f"git+{explicit_url}"
            )
        elif expected_url_kind == "remote" and remote_url is not None:
            cleaned_remote = remote_url.strip()
            expected_url = (
                cleaned_remote
                if cleaned_remote.startswith("git+")
                else f"git+{cleaned_remote}"
            )
        else:
            pytest.fail(expected_url_kind)

        assert repo_entry == {"repo": expected_url}
    else:
        if config_file.exists():
            import yaml

            with config_file.open(encoding="utf-8") as fh:
                config_data = yaml.safe_load(fh)
            if config_data is not None:
                workspace = config_data.get("~/study/python/")
                if workspace is not None:
                    assert repo_name not in workspace
        if not dry_run:
            assert "Aborted import" in log_output


def test_add_repo_dry_run_contracts_config_path(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Dry-run logging shows tilde-shortened config file paths."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_path = tmp_path / ".vcspull.yaml"

    add_repo(
        name="tilde-repo",
        url="git+https://example.com/tilde-repo.git",
        config_file_path_str=str(config_path),
        path=str(tmp_path / "projects/tilde-repo"),
        workspace_root_path=None,
        dry_run=True,
    )

    assert "~/.vcspull.yaml" in caplog.text


@pytest.mark.parametrize(
    ("folder", "problem"),
    [
        ("", "is not a checkout. Pass the URL to clone it from: --url URL"),
        (".git", "is a Git checkout without a remote named 'origin'. Pass the URL"),
        (".hg", "is a Mercurial checkout. Pass the URL to clone it from: --url hg+URL"),
        (".svn", "is a Subversion checkout. Pass the URL to clone it from: --url svn+"),
    ],
    ids=["plain", "git", "hg", "svn"],
)
def test_add_refuses_a_folder_that_sync_cannot_clone(
    folder: str,
    problem: str,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """It recorded the path as the URL, and every sync of the entry failed."""
    monkeypatch.setenv("HOME", str(tmp_path))
    checkout = tmp_path / "code" / "flask"
    if folder == ".git":
        init_git_repo(checkout, None)
    else:
        (checkout / folder).mkdir(parents=True)
    command = ["add", str(checkout), "--yes", "--file", str(tmp_path / "repos.yaml")]

    with pytest.raises(SystemExit) as error:
        cli(command)
    assert error.value.code == 1
    assert f"~/code/flask {problem}" in capsys.readouterr().err
    assert not (tmp_path / "repos.yaml").exists()

    cli([*command, "--url", "git+https://github.com/pallets/flask.git"])
    assert (tmp_path / "repos.yaml").exists()


def test_handle_add_command_abort_uses_private_path(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Aborted add command logs repo path with home collapsed."""
    caplog.set_level(logging.INFO)

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(home)
    # Ensure PrivatePath resolves tilde within the temp home directory.
    monkeypatch.setattr(pathlib.Path, "home", lambda: home)

    repo_path = home / "study/python/pytest-docker"
    init_git_repo(repo_path, "https://github.com/avast/pytest-docker")

    args = argparse.Namespace(
        repo_path=str(repo_path),
        override_name=None,
        url=None,
        config=str(home / ".vcspull.yaml"),
        workspace_root_path=None,
        dry_run=False,
        assume_yes=False,
        merge_duplicates=True,
    )

    # Mock stdin as a TTY alongside builtins.input so interactive prompts run.
    monkeypatch.setattr(
        "sys.stdin", type("FakeTTY", (), {"isatty": lambda self: True})()
    )
    monkeypatch.setattr("builtins.input", lambda _: "n")

    handle_add_command(args)

    expected_path = str(PrivatePath(repo_path))
    assert f"Aborted import of 'pytest-docker' from {expected_path}" in caplog.text


def test_add_parser_rejects_extra_positional() -> None:
    """Passing both name and URL should raise a parse error in the new parser."""
    parser = argparse.ArgumentParser(prog="vcspull")
    subparsers = parser.add_subparsers(dest="command", required=True)
    add_parser = subparsers.add_parser("add")
    create_add_subparser(add_parser)

    with pytest.raises(SystemExit):
        parser.parse_args(["add", "name", "https://example.com/repo.git"])


class NoMergePreservationFixture(t.NamedTuple):
    """Fixture for asserting --no-merge keeps duplicate sections intact."""

    test_id: str
    initial_yaml: str
    expected_original_repos: tuple[str, ...]
    new_repo_name: str
    new_repo_url: str
    workspace_label: str


NO_MERGE_PRESERVATION_FIXTURES: list[NoMergePreservationFixture] = [
    NoMergePreservationFixture(
        test_id="duplicate-root-yaml",
        initial_yaml=textwrap.dedent(
            """\
            ~/study/python/:
              Flexget:
                repo: git+https://github.com/Flexget/Flexget.git
              MyST-Parser:
                repo: git@github.com:executablebooks/MyST-Parser.git
              RootTheBox:
                repo: git+https://github.com/moloch--/RootTheBox.git
            ~/study/python/:
              bubbles:
                repo: git+https://github.com/Stiivi/bubbles.git
              cubes:
                repo: git+https://github.com/Stiivi/cubes.git
            """,
        ),
        expected_original_repos=(
            "Flexget",
            "MyST-Parser",
            "RootTheBox",
            "bubbles",
            "cubes",
        ),
        new_repo_name="pytest-docker",
        new_repo_url="git+https://github.com/avast/pytest-docker",
        workspace_label="~/study/python/",
    ),
]


@pytest.mark.parametrize(
    list(NoMergePreservationFixture._fields),
    NO_MERGE_PRESERVATION_FIXTURES,
    ids=[fixture.test_id for fixture in NO_MERGE_PRESERVATION_FIXTURES],
)
def test_add_repo_no_merge_preserves_duplicate_sections(
    test_id: str,
    initial_yaml: str,
    expected_original_repos: tuple[str, ...],
    new_repo_name: str,
    new_repo_url: str,
    workspace_label: str,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """CLI add should not drop duplicate workspace sections when --no-merge."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(initial_yaml, encoding="utf-8")

    repo_path = tmp_path / "study/python" / new_repo_name
    repo_path.mkdir(parents=True, exist_ok=True)

    (
        _initial_config,
        initial_duplicates,
        initial_items,
    ) = DuplicateAwareConfigReader.load_with_duplicates(config_file)
    assert workspace_label in initial_duplicates
    assert len(initial_duplicates[workspace_label]) == 2
    assert [key for key, _ in initial_items] == [workspace_label, workspace_label]

    add_repo(
        name=new_repo_name,
        url=new_repo_url,
        config_file_path_str=str(config_file),
        path=str(repo_path),
        workspace_root_path=workspace_label,
        dry_run=False,
        merge_duplicates=False,
    )

    (
        _final_config,
        duplicate_sections,
        final_items,
    ) = DuplicateAwareConfigReader.load_with_duplicates(config_file)

    assert [key for key, _ in final_items] == [
        workspace_label,
        workspace_label,
    ], f"{test_id}: final items unexpectedly merged"

    assert workspace_label in duplicate_sections, f"{test_id}: workspace missing"
    workspace_entries = duplicate_sections[workspace_label]
    assert len(workspace_entries) == 2, f"{test_id}: duplicate sections collapsed"

    combined_repos: set[str] = set()
    contains_new_repo = False

    for entry in workspace_entries:
        assert isinstance(entry, dict), f"{test_id}: workspace entry not dict"
        combined_repos.update(entry.keys())
        if new_repo_name in entry:
            contains_new_repo = True

    expected_repos = set(expected_original_repos) | {new_repo_name}
    assert combined_repos == expected_repos, f"{test_id}: repositories mismatch"
    assert contains_new_repo, f"{test_id}: new repo missing from duplicate sections"


def test_handle_add_command_workspace_label_from_workspace_root(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CLI add should label workspace roots with their tilde path even from root cwd."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))

    workspace_root = tmp_path / "study/python"
    repo_path = workspace_root / "pytest-docker"
    init_git_repo(repo_path, remote_url="https://github.com/avast/pytest-docker")

    monkeypatch.chdir(workspace_root)

    config_file = tmp_path / ".vcspull.yaml"

    args = argparse.Namespace(
        repo_path=str(repo_path),
        url=None,
        override_name=None,
        config=str(config_file),
        workspace_root_path=None,
        dry_run=False,
        assume_yes=True,
        merge_duplicates=True,
    )

    handle_add_command(args)

    expected_label = "~/study/python/"
    assert expected_label in caplog.text

    import yaml

    with config_file.open(encoding="utf-8") as fh:
        config_data = yaml.safe_load(fh)

    assert expected_label in config_data


@pytest.mark.parametrize("merge_duplicates", [True, False])
def test_handle_add_command_workspace_label_variants(
    merge_duplicates: bool,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Path-first adds should keep tilde workspaces regardless of merge flag."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))

    workspace_root = tmp_path / "study/python"
    repo_path = workspace_root / "pytest-docker"
    init_git_repo(repo_path, remote_url="https://github.com/avast/pytest-docker")

    monkeypatch.chdir(workspace_root)

    config_file = tmp_path / ".vcspull.yaml"

    args = argparse.Namespace(
        repo_path=str(repo_path),
        url=None,
        override_name=None,
        config=str(config_file),
        workspace_root_path=None,
        dry_run=False,
        assume_yes=True,
        merge_duplicates=merge_duplicates,
    )

    handle_add_command(args)

    expected_label = "~/study/python/"

    assert expected_label in caplog.text

    import yaml

    with config_file.open(encoding="utf-8") as fh:
        config_data = yaml.safe_load(fh) or {}

    assert expected_label in config_data
    assert "./" not in config_data


def test_handle_add_command_preserves_existing_dot_workspace_section(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Existing './' sections should be preserved when they match the workspace."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))

    workspace_root = tmp_path / "study/python"
    repo_path = workspace_root / "pytest-docker"
    init_git_repo(repo_path, remote_url="https://github.com/avast/pytest-docker")

    monkeypatch.chdir(workspace_root)

    config_file = tmp_path / ".vcspull.yaml"
    import yaml

    config_file.write_text(
        yaml.dump(
            {
                "./": {
                    "existing": {
                        "repo": "git+https://github.com/example/existing.git",
                    },
                },
            },
        ),
        encoding="utf-8",
    )

    args = argparse.Namespace(
        repo_path=str(repo_path),
        url=None,
        override_name=None,
        config=str(config_file),
        workspace_root_path=None,
        dry_run=False,
        assume_yes=True,
        merge_duplicates=True,
    )

    handle_add_command(args)

    with config_file.open(encoding="utf-8") as fh:
        config_data = yaml.safe_load(fh) or {}

    assert "./" in config_data
    assert "existing" in config_data["./"]
    assert "pytest-docker" in config_data["./"]


# ---------------------------------------------------------------------------
# AddAction classifier unit tests
# ---------------------------------------------------------------------------

_ADD_SSH = "git+git@github.com:testuser/repo1.git"


class AddActionFixture(t.NamedTuple):
    """Fixture for _classify_add_action unit tests."""

    test_id: str
    existing_entry: dict[str, t.Any] | str | None
    expected_action: AddAction


ADD_ACTION_FIXTURES: list[AddActionFixture] = [
    AddActionFixture("add-new", None, AddAction.ADD),
    AddActionFixture("skip-existing", {"repo": _ADD_SSH}, AddAction.SKIP_EXISTING),
    AddActionFixture(
        "skip-pinned-global",
        {"repo": _ADD_SSH, "options": {"pin": True}},
        AddAction.SKIP_PINNED,
    ),
    AddActionFixture(
        "skip-pinned-add-specific",
        {"repo": _ADD_SSH, "options": {"pin": {"add": True}}},
        AddAction.SKIP_PINNED,
    ),
    AddActionFixture(
        "not-pinned-import-only",
        {"repo": _ADD_SSH, "options": {"pin": {"import": True}}},
        AddAction.SKIP_EXISTING,
    ),
    AddActionFixture("str-entry", _ADD_SSH, AddAction.SKIP_EXISTING),
]


@pytest.mark.parametrize(
    list(AddActionFixture._fields),
    ADD_ACTION_FIXTURES,
    ids=[f.test_id for f in ADD_ACTION_FIXTURES],
)
def test_classify_add_action(
    test_id: str,
    existing_entry: dict[str, t.Any] | str | None,
    expected_action: AddAction,
) -> None:
    """Test _classify_add_action covers all permutations."""
    action = _classify_add_action(existing_entry)
    assert action == expected_action


# ---------------------------------------------------------------------------
# add_repo skip-path coverage (SKIP_PINNED, SKIP_EXISTING)
# ---------------------------------------------------------------------------


class AddRepoSkipFixture(t.NamedTuple):
    """Fixture for add_repo skip scenarios (SKIP_PINNED, SKIP_EXISTING)."""

    test_id: str
    preexisting_config: dict[str, t.Any]
    add_name: str
    add_url: str
    merge_duplicates: bool
    dry_run: bool
    workspace_root_path: str | None
    chdir_subpath: str | None
    expected_log_fragments: list[str]
    expected_in_config: dict[str, t.Any]


ADD_REPO_SKIP_FIXTURES: list[AddRepoSkipFixture] = [
    AddRepoSkipFixture(
        test_id="skip-pinned-merge",
        preexisting_config={
            "~/code/": {
                "myrepo": {
                    "repo": "git+https://github.com/user/myrepo.git",
                    "options": {"pin": True, "pin_reason": "company fork"},
                },
            },
        },
        add_name="myrepo",
        add_url="git+https://github.com/other/myrepo.git",
        merge_duplicates=True,
        dry_run=False,
        workspace_root_path="~/code/",
        chdir_subpath=None,
        expected_log_fragments=["is pinned", "company fork"],
        expected_in_config={
            "~/code/": {
                "myrepo": {
                    "repo": "git+https://github.com/user/myrepo.git",
                    "options": {"pin": True, "pin_reason": "company fork"},
                },
            },
        },
    ),
    AddRepoSkipFixture(
        test_id="skip-pinned-no-merge",
        preexisting_config={
            "~/code/": {
                "myrepo": {
                    "repo": "git+https://github.com/user/myrepo.git",
                    "options": {"pin": True},
                },
            },
        },
        add_name="myrepo",
        add_url="git+https://github.com/other/myrepo.git",
        merge_duplicates=False,
        dry_run=False,
        workspace_root_path="~/code/",
        chdir_subpath=None,
        expected_log_fragments=["is pinned"],
        expected_in_config={
            "~/code/": {
                "myrepo": {
                    "repo": "git+https://github.com/user/myrepo.git",
                    "options": {"pin": True},
                },
            },
        },
    ),
    AddRepoSkipFixture(
        test_id="skip-pinned-relabel-saves",
        preexisting_config={
            "~/code/": {
                "myrepo": {
                    "repo": "git+https://github.com/user/myrepo.git",
                    "options": {"pin": True},
                },
            },
        },
        add_name="myrepo",
        add_url="git+https://github.com/other/myrepo.git",
        merge_duplicates=True,
        dry_run=False,
        workspace_root_path="./",
        chdir_subpath="code",
        expected_log_fragments=["is pinned", "adjustments saved"],
        expected_in_config={
            "./": {
                "myrepo": {
                    "repo": "git+https://github.com/user/myrepo.git",
                    "options": {"pin": True},
                },
            },
        },
    ),
    AddRepoSkipFixture(
        test_id="skip-existing-no-merge",
        preexisting_config={
            "~/code/": {
                "myrepo": {
                    "repo": "git+https://github.com/user/myrepo.git",
                },
            },
        },
        add_name="myrepo",
        add_url="git+https://github.com/other/myrepo.git",
        merge_duplicates=False,
        dry_run=False,
        workspace_root_path="~/code/",
        chdir_subpath=None,
        expected_log_fragments=["already exists"],
        expected_in_config={
            "~/code/": {
                "myrepo": {
                    "repo": "git+https://github.com/user/myrepo.git",
                },
            },
        },
    ),
    AddRepoSkipFixture(
        test_id="skip-pinned-no-merge-relabel-saves",
        preexisting_config={
            "~/code/": {
                "myrepo": {
                    "repo": "git+https://github.com/user/myrepo.git",
                    "options": {"pin": True},
                },
            },
        },
        add_name="myrepo",
        add_url="git+https://github.com/other/myrepo.git",
        merge_duplicates=False,
        dry_run=False,
        workspace_root_path="./",
        chdir_subpath="code",
        expected_log_fragments=["is pinned", "adjustments saved"],
        expected_in_config={
            "./": {
                "myrepo": {
                    "repo": "git+https://github.com/user/myrepo.git",
                    "options": {"pin": True},
                },
            },
        },
    ),
    AddRepoSkipFixture(
        test_id="skip-existing-no-merge-relabel-saves",
        preexisting_config={
            "~/code/": {
                "myrepo": {
                    "repo": "git+https://github.com/user/myrepo.git",
                },
            },
        },
        add_name="myrepo",
        add_url="git+https://github.com/other/myrepo.git",
        merge_duplicates=False,
        dry_run=False,
        workspace_root_path="./",
        chdir_subpath="code",
        expected_log_fragments=["already exists", "adjustments saved"],
        expected_in_config={
            "./": {
                "myrepo": {
                    "repo": "git+https://github.com/user/myrepo.git",
                },
            },
        },
    ),
]


@pytest.mark.parametrize(
    list(AddRepoSkipFixture._fields),
    ADD_REPO_SKIP_FIXTURES,
    ids=[f.test_id for f in ADD_REPO_SKIP_FIXTURES],
)
def test_add_repo_skip(
    test_id: str,
    preexisting_config: dict[str, t.Any],
    add_name: str,
    add_url: str,
    merge_duplicates: bool,
    dry_run: bool,
    workspace_root_path: str | None,
    chdir_subpath: str | None,
    expected_log_fragments: list[str],
    expected_in_config: dict[str, t.Any],
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that add_repo skips pinned/existing repos and handles relabelling."""
    import yaml

    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))

    # Only a file in the working directory may call that directory ``./``.
    target_dir = tmp_path / (chdir_subpath or ".")
    target_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(target_dir)
    config_file = target_dir / ".vcspull.yaml"
    config_file.write_text(
        yaml.dump(preexisting_config),
        encoding="utf-8",
    )

    add_repo(
        name=add_name,
        url=add_url,
        config_file_path_str=str(config_file),
        path=None,
        workspace_root_path=workspace_root_path,
        dry_run=dry_run,
        merge_duplicates=merge_duplicates,
    )

    log_output = caplog.text
    for fragment in expected_log_fragments:
        assert fragment in log_output, (
            f"Expected '{fragment}' in log output for {test_id}, got: {log_output}"
        )

    with config_file.open(encoding="utf-8") as fh:
        actual_config = yaml.safe_load(fh)

    for workspace, repos in expected_in_config.items():
        assert workspace in actual_config, (
            f"Expected workspace '{workspace}' in config for {test_id}"
        )
        for repo_name, repo_data in repos.items():
            assert repo_name in actual_config[workspace], (
                f"Expected repo '{repo_name}' in workspace '{workspace}' for {test_id}"
            )
            assert actual_config[workspace][repo_name] == repo_data


# ---------------------------------------------------------------------------
# add_repo no-merge JSON save dispatch
# ---------------------------------------------------------------------------


def test_add_repo_no_merge_json_save(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that add_repo saves JSON correctly in the no-merge success path."""
    import json

    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.json"
    initial_data = {
        "~/code/": {
            "myrepo": {"repo": "git+https://github.com/user/myrepo.git"},
        },
    }
    config_file.write_text(json.dumps(initial_data, indent=2), encoding="utf-8")

    add_repo(
        name="newrepo",
        url="git+https://github.com/user/newrepo.git",
        config_file_path_str=str(config_file),
        path=None,
        workspace_root_path="~/code/",
        dry_run=False,
        merge_duplicates=False,
    )

    assert "Successfully added" in caplog.text

    with config_file.open(encoding="utf-8") as fh:
        result = json.load(fh)

    assert "~/code/" in result
    assert "myrepo" in result["~/code/"]
    assert "newrepo" in result["~/code/"]


# ---------------------------------------------------------------------------
# _collapse_ordered_items_to_dict unit tests
# ---------------------------------------------------------------------------


class CollapseOrderedItemsFixture(t.NamedTuple):
    """Fixture for _collapse_ordered_items_to_dict unit tests."""

    test_id: str
    ordered_items: list[_OrderedItem]
    expected_labels: list[str]
    expected_repo_keys: dict[str, set[str]]


COLLAPSE_ORDERED_ITEMS_FIXTURES: list[CollapseOrderedItemsFixture] = [
    CollapseOrderedItemsFixture(
        test_id="merge-duplicate-labels",
        ordered_items=[
            {"label": "~/code/", "section": {"repo1": {"repo": "git+a"}}},
            {"label": "~/code/", "section": {"repo2": {"repo": "git+b"}}},
        ],
        expected_labels=["~/code/"],
        expected_repo_keys={"~/code/": {"repo1", "repo2"}},
    ),
    CollapseOrderedItemsFixture(
        test_id="distinct-labels",
        ordered_items=[
            {"label": "~/code/", "section": {"repo1": {"repo": "git+a"}}},
            {"label": "~/work/", "section": {"repo2": {"repo": "git+b"}}},
        ],
        expected_labels=["~/code/", "~/work/"],
        expected_repo_keys={
            "~/code/": {"repo1"},
            "~/work/": {"repo2"},
        },
    ),
]


@pytest.mark.parametrize(
    list(CollapseOrderedItemsFixture._fields),
    COLLAPSE_ORDERED_ITEMS_FIXTURES,
    ids=[f.test_id for f in COLLAPSE_ORDERED_ITEMS_FIXTURES],
)
def test_collapse_ordered_items_to_dict(
    test_id: str,
    ordered_items: list[_OrderedItem],
    expected_labels: list[str],
    expected_repo_keys: dict[str, set[str]],
) -> None:
    """Test _collapse_ordered_items_to_dict merges/separates labels correctly."""
    result = _collapse_ordered_items_to_dict(ordered_items)

    assert list(result.keys()) == expected_labels

    for label, expected_keys in expected_repo_keys.items():
        assert label in result
        assert set(result[label].keys()) == expected_keys


TWO_ROOT_CONFIG = textwrap.dedent(
    """\
    ~/code/:
      existing: git+https://example.com/existing.git
    ~/study/:
      other: git+https://example.com/other.git
    """,
)


class UrlAddFixture(t.NamedTuple):
    """Fixture describing CLI URL-mode add scenarios."""

    test_id: str
    repo_url: str
    override_name: str | None
    workspace_override: str | None
    preexisting_yaml: str | None
    prompt_response: str | None
    assume_yes: bool
    expected_name: str
    expected_workspace: str
    expected_url: str
    expected_written: bool


URL_ADD_FIXTURES: list[UrlAddFixture] = [
    UrlAddFixture(
        test_id="url-defaults-to-first-declared-root",
        repo_url="https://github.com/pallets/flask.git",
        override_name=None,
        workspace_override=None,
        preexisting_yaml=TWO_ROOT_CONFIG,
        prompt_response=None,
        assume_yes=True,
        expected_name="flask",
        expected_workspace="~/code/",
        expected_url="git+https://github.com/pallets/flask.git",
        expected_written=True,
    ),
    UrlAddFixture(
        test_id="url-selects-second-declared-root",
        repo_url="https://github.com/psf/requests.git",
        override_name=None,
        workspace_override=None,
        preexisting_yaml=TWO_ROOT_CONFIG,
        prompt_response="2",
        assume_yes=False,
        expected_name="requests",
        expected_workspace="~/study/",
        expected_url="git+https://github.com/psf/requests.git",
        expected_written=True,
    ),
    UrlAddFixture(
        test_id="url-declined-writes-nothing",
        repo_url="https://github.com/psf/requests.git",
        override_name=None,
        workspace_override=None,
        preexisting_yaml=TWO_ROOT_CONFIG,
        prompt_response="n",
        assume_yes=False,
        expected_name="requests",
        expected_workspace="~/code/",
        expected_url="git+https://github.com/psf/requests.git",
        expected_written=False,
    ),
    UrlAddFixture(
        test_id="url-out-of-range-selection-aborts",
        repo_url="https://github.com/psf/requests.git",
        override_name=None,
        workspace_override=None,
        preexisting_yaml=TWO_ROOT_CONFIG,
        prompt_response="9",
        assume_yes=False,
        expected_name="requests",
        expected_workspace="~/code/",
        expected_url="git+https://github.com/psf/requests.git",
        expected_written=False,
    ),
    UrlAddFixture(
        test_id="url-workspace-override-skips-prompt-list",
        repo_url="https://github.com/pallets/flask.git",
        override_name=None,
        workspace_override="~/projects/",
        preexisting_yaml=TWO_ROOT_CONFIG,
        prompt_response=None,
        assume_yes=True,
        expected_name="flask",
        expected_workspace="~/projects/",
        expected_url="git+https://github.com/pallets/flask.git",
        expected_written=True,
    ),
    UrlAddFixture(
        test_id="url-no-declared-roots-falls-back-to-cwd",
        repo_url="https://github.com/pallets/flask.git",
        override_name=None,
        workspace_override=None,
        preexisting_yaml=None,
        prompt_response=None,
        assume_yes=True,
        expected_name="flask",
        expected_workspace="~/",
        expected_url="git+https://github.com/pallets/flask.git",
        expected_written=True,
    ),
    UrlAddFixture(
        test_id="url-scp-style-preserved-verbatim",
        repo_url="git@github.com:vcs-python/libvcs.git",
        override_name=None,
        workspace_override="~/code/",
        preexisting_yaml=TWO_ROOT_CONFIG,
        prompt_response=None,
        assume_yes=True,
        expected_name="libvcs",
        expected_workspace="~/code/",
        expected_url="git@github.com:vcs-python/libvcs.git",
        expected_written=True,
    ),
    UrlAddFixture(
        test_id="url-explicit-git-plus-prefix-kept",
        repo_url="git+https://github.com/pallets/flask.git",
        override_name=None,
        workspace_override="~/code/",
        preexisting_yaml=TWO_ROOT_CONFIG,
        prompt_response=None,
        assume_yes=True,
        expected_name="flask",
        expected_workspace="~/code/",
        expected_url="git+https://github.com/pallets/flask.git",
        expected_written=True,
    ),
    UrlAddFixture(
        test_id="url-of-a-subversion-repository",
        repo_url="svn+https://svn.example.org/flask/trunk",
        override_name=None,
        workspace_override=None,
        preexisting_yaml=TWO_ROOT_CONFIG,
        prompt_response=None,
        assume_yes=True,
        expected_name="flask",
        expected_workspace="~/code/",
        expected_url="svn+https://svn.example.org/flask/trunk",
        expected_written=True,
    ),
    UrlAddFixture(
        test_id="url-name-override",
        repo_url="https://github.com/pallets/flask.git",
        override_name="flask-alias",
        workspace_override="~/code/",
        preexisting_yaml=TWO_ROOT_CONFIG,
        prompt_response=None,
        assume_yes=True,
        expected_name="flask-alias",
        expected_workspace="~/code/",
        expected_url="git+https://github.com/pallets/flask.git",
        expected_written=True,
    ),
]


@pytest.mark.parametrize(
    list(UrlAddFixture._fields),
    URL_ADD_FIXTURES,
    ids=[fixture.test_id for fixture in URL_ADD_FIXTURES],
)
def test_handle_add_command_url_mode(
    test_id: str,
    repo_url: str,
    override_name: str | None,
    workspace_override: str | None,
    preexisting_yaml: str | None,
    prompt_response: str | None,
    assume_yes: bool,
    expected_name: str,
    expected_workspace: str,
    expected_url: str,
    expected_written: bool,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """CLI URL mode declares a repository without requiring a checkout."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    if preexisting_yaml is not None:
        config_file.write_text(preexisting_yaml, encoding="utf-8")

    # Mock stdin as a TTY alongside builtins.input so interactive prompts run.
    monkeypatch.setattr(
        "sys.stdin", type("FakeTTY", (), {"isatty": lambda self: True})()
    )
    monkeypatch.setattr(
        "builtins.input",
        lambda _: prompt_response if prompt_response is not None else "y",
    )

    args = argparse.Namespace(
        repo_path=repo_url,
        url=None,
        override_name=override_name,
        config=str(config_file),
        workspace_root_path=workspace_override,
        dry_run=False,
        assume_yes=assume_yes,
        merge_duplicates=True,
    )

    handle_add_command(args)

    import yaml

    if not expected_written:
        assert "Aborted import" in caplog.text
        config_data = yaml.safe_load(config_file.read_text(encoding="utf-8"))
        for section in config_data.values():
            assert expected_name not in section
        return

    config_data = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert expected_workspace in config_data
    assert config_data[expected_workspace][expected_name] == {"repo": expected_url}

    # Declaring must not touch the filesystem; sync does the cloning.
    destination = (
        pathlib.Path(expected_workspace.replace("~", str(tmp_path), 1)) / expected_name
    )
    assert not destination.exists()


def test_handle_add_command_url_rejects_redundant_url_flag(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Passing a URL argument and --url together is ambiguous, so it errors."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"

    args = argparse.Namespace(
        repo_path="https://github.com/pallets/flask.git",
        url="https://github.com/psf/requests.git",
        override_name=None,
        config=str(config_file),
        workspace_root_path="~/code/",
        dry_run=False,
        assume_yes=True,
        merge_duplicates=True,
    )

    handle_add_command(args)

    assert "Cannot combine a repository URL argument with --url" in caplog.text
    assert not config_file.exists()


def test_handle_add_command_existing_directory_wins_over_url(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A directory that parses as a URL is still treated as a path.

    ``git@github.com:flask.git`` is both a valid scp-style remote and a legal
    single-segment directory name, so it pins down the precedence rule.
    """
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    ambiguous = "git@github.com:flask.git"
    repo_path = tmp_path / "workspace" / ambiguous
    init_git_repo(repo_path, "https://github.com/pallets/flask.git")

    config_file = tmp_path / ".vcspull.yaml"

    monkeypatch.setattr("builtins.input", lambda _: "y")

    args = argparse.Namespace(
        repo_path=str(repo_path),
        url=None,
        override_name=None,
        config=str(config_file),
        workspace_root_path=None,
        dry_run=False,
        assume_yes=True,
        merge_duplicates=True,
    )

    handle_add_command(args)

    import yaml

    config_data = yaml.safe_load(config_file.read_text(encoding="utf-8"))

    # Path mode: the name comes from the directory and the URL from its remote.
    assert config_data["~/workspace/"][ambiguous] == {
        "repo": "git+https://github.com/pallets/flask.git",
    }


def test_handle_add_command_prompt_declines_non_decimal_digit(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """'²' is a digit but not an ``int()``, so it declines instead of raising."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(TWO_ROOT_CONFIG, encoding="utf-8")
    before = config_file.read_text(encoding="utf-8")

    # str.isdigit() accepts '²' but int() rejects it; str.isdecimal() does not.
    assert "²".isdigit()
    assert not "²".isdecimal()

    # Mock stdin as a TTY alongside builtins.input so interactive prompts run.
    monkeypatch.setattr(
        "sys.stdin", type("FakeTTY", (), {"isatty": lambda self: True})()
    )
    monkeypatch.setattr("builtins.input", lambda _: "²")

    args = argparse.Namespace(
        repo_path="https://github.com/pallets/click.git",
        url=None,
        override_name=None,
        config=str(config_file),
        workspace_root_path=None,
        dry_run=False,
        assume_yes=False,
        merge_duplicates=True,
    )

    handle_add_command(args)

    assert "Aborted import" in caplog.text
    assert config_file.read_text(encoding="utf-8") == before


class ParseRepoUrlFixture(t.NamedTuple):
    """Fixture describing how a URL splits into a name, URL, and revision."""

    test_id: str
    repo_url: str
    expected_name: str | None
    expected_url: str
    expected_rev: str | None


PARSE_REPO_URL_FIXTURES: list[ParseRepoUrlFixture] = [
    ParseRepoUrlFixture(
        test_id="https-dot-git",
        repo_url="https://github.com/pallets/flask.git",
        expected_name="flask",
        expected_url="https://github.com/pallets/flask.git",
        expected_rev=None,
    ),
    ParseRepoUrlFixture(
        test_id="pip-prefixed",
        repo_url="git+https://github.com/pallets/flask.git",
        expected_name="flask",
        expected_url="git+https://github.com/pallets/flask.git",
        expected_rev=None,
    ),
    ParseRepoUrlFixture(
        test_id="scp-style",
        repo_url="git@github.com:vcs-python/libvcs.git",
        expected_name="libvcs",
        expected_url="git@github.com:vcs-python/libvcs.git",
        expected_rev=None,
    ),
    ParseRepoUrlFixture(
        test_id="trailing-slash",
        repo_url="https://github.com/pallets/flask/",
        expected_name="flask",
        expected_url="https://github.com/pallets/flask/",
        expected_rev=None,
    ),
    ParseRepoUrlFixture(
        test_id="no-git-suffix",
        repo_url="https://github.com/pallets/flask",
        expected_name="flask",
        expected_url="https://github.com/pallets/flask",
        expected_rev=None,
    ),
    ParseRepoUrlFixture(
        test_id="pip-file-url-keeps-suffix-on-path",
        repo_url="git+file:///srv/git/flask.git",
        expected_name="flask",
        expected_url="git+file:///srv/git/flask.git",
        expected_rev=None,
    ),
    ParseRepoUrlFixture(
        test_id="pip-rev-splits-out",
        repo_url="git+https://github.com/pallets/flask.git@v1.0",
        expected_name="flask",
        expected_url="git+https://github.com/pallets/flask.git",
        expected_rev="v1.0",
    ),
    ParseRepoUrlFixture(
        test_id="pip-rev-with-slash",
        repo_url="git+ssh://git@github.com/pallets/flask.git@release/1.x",
        expected_name="flask",
        expected_url="git+ssh://git@github.com/pallets/flask.git",
        expected_rev="release/1.x",
    ),
    ParseRepoUrlFixture(
        test_id="no-path-segment-yields-no-name",
        repo_url="https://host/.git",
        expected_name=None,
        expected_url="https://host/.git",
        expected_rev=None,
    ),
    ParseRepoUrlFixture(
        test_id="mercurial-over-ssh",
        repo_url="hg+ssh://hg@example.org/team/flask@tip",
        expected_name="flask",
        expected_url="hg+ssh://hg@example.org/team/flask",
        expected_rev="tip",
    ),
    ParseRepoUrlFixture(
        test_id="subversion-file",
        repo_url="svn+file:///srv/svn/flask/trunk/",
        expected_name="flask",
        expected_url="svn+file:///srv/svn/flask/trunk/",
        expected_rev=None,
    ),
    ParseRepoUrlFixture(
        test_id="only-trunk-yields-no-name",
        repo_url="svn+https://svn.example.org/trunk",
        expected_name=None,
        expected_url="svn+https://svn.example.org/trunk",
        expected_rev=None,
    ),
]


@pytest.mark.parametrize(
    list(ParseRepoUrlFixture._fields),
    PARSE_REPO_URL_FIXTURES,
    ids=[fixture.test_id for fixture in PARSE_REPO_URL_FIXTURES],
)
def test_parse_repo_url(
    test_id: str,
    repo_url: str,
    expected_name: str | None,
    expected_url: str,
    expected_rev: str | None,
) -> None:
    """URL names and revisions come from libvcs's parse, not string surgery."""
    parsed = _parse_repo_url(repo_url)

    assert parsed.name == expected_name
    assert parsed.url == expected_url
    assert parsed.rev == expected_rev


def test_handle_add_command_url_without_derivable_name_errors(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A URL with no path segment names ``--name`` rather than writing a key."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(TWO_ROOT_CONFIG, encoding="utf-8")
    before = config_file.read_text(encoding="utf-8")

    args = argparse.Namespace(
        repo_path="https://host/.git",
        url=None,
        override_name=None,
        config=str(config_file),
        workspace_root_path="~/code/",
        dry_run=False,
        assume_yes=True,
        merge_duplicates=True,
    )

    handle_add_command(args)

    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "--name" in errors[0].getMessage()
    assert config_file.read_text(encoding="utf-8") == before


def test_handle_add_command_url_without_derivable_name_accepts_override(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """``--name`` supplies what the URL cannot, so the entry still lands."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(TWO_ROOT_CONFIG, encoding="utf-8")

    args = argparse.Namespace(
        repo_path="https://host/.git",
        url=None,
        override_name="bare",
        config=str(config_file),
        workspace_root_path="~/code/",
        dry_run=False,
        assume_yes=True,
        merge_duplicates=True,
    )

    handle_add_command(args)

    import yaml

    config_data = yaml.safe_load(config_file.read_text(encoding="utf-8"))

    assert config_data["~/code/"]["bare"] == {"repo": "git+https://host/.git"}


def test_handle_add_command_url_rev_becomes_option(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """A pip-style ``@rev`` is recorded as ``working_copy.rev``, not in the URL."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(TWO_ROOT_CONFIG, encoding="utf-8")

    args = argparse.Namespace(
        repo_path="git+https://github.com/pallets/flask.git@v1.0",
        url=None,
        override_name=None,
        config=str(config_file),
        workspace_root_path="~/code/",
        dry_run=False,
        assume_yes=True,
        merge_duplicates=True,
    )

    handle_add_command(args)

    import yaml

    config_data = yaml.safe_load(config_file.read_text(encoding="utf-8"))

    assert config_data["~/code/"]["flask"] == {
        "repo": "git+https://github.com/pallets/flask.git",
        "working_copy": {"rev": "v1.0"},
    }


def test_handle_add_command_url_rev_conflicts_with_pin(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A revision in the URL and ``--pin`` name the same field, so it errors."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(TWO_ROOT_CONFIG, encoding="utf-8")
    before = config_file.read_text(encoding="utf-8")

    args = argparse.Namespace(
        repo_path="git+https://github.com/pallets/flask.git@v1.0",
        url=None,
        override_name=None,
        config=str(config_file),
        workspace_root_path="~/code/",
        pin="v2.0",
        dry_run=False,
        assume_yes=True,
        merge_duplicates=True,
    )

    handle_add_command(args)

    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "--pin" in errors[0].getMessage()
    assert config_file.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    ("options", "destination"),
    [("", None), ("--name lib", "~/src/lib"), ("--workspace ~/code/", "~/code/tool")],
)
def test_add_says_when_sync_will_not_use_the_checkout(
    options: str,
    destination: str | None,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The preview named the checkout, and ``sync`` cloned a second one."""
    from vcspull.cli import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.chdir(tmp_path)
    checkout = tmp_path / "src/tool"
    init_git_repo(checkout, "https://example.com/tool.git")

    cli(["add", str(checkout), "--dry-run", "-f", "c.yaml", *options.split()])

    output, warnings = capsys.readouterr()
    assert f"↳ path: {destination or '~/src/tool'}\n" in output
    assert ("not use ~/src/tool. Move the checkout there" in warnings) is bool(
        destination
    )


def test_handle_add_command_preview_matches_chosen_workspace(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Picking a non-default root previews that root, not the default."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(TWO_ROOT_CONFIG, encoding="utf-8")

    # Mock stdin as a TTY alongside builtins.input so interactive prompts run.
    monkeypatch.setattr(
        "sys.stdin", type("FakeTTY", (), {"isatty": lambda self: True})()
    )
    monkeypatch.setattr("builtins.input", lambda _: "2")

    args = argparse.Namespace(
        repo_path="https://github.com/psf/requests.git",
        url=None,
        override_name=None,
        config=str(config_file),
        workspace_root_path=None,
        dry_run=False,
        assume_yes=False,
        merge_duplicates=True,
    )

    handle_add_command(args)

    plain = re.sub(r"\x1b\[[0-9;]*m", "", caplog.text)

    workspace_lines = [line for line in plain.splitlines() if "workspace: " in line]
    path_lines = [line for line in plain.splitlines() if "path: " in line]

    # Announced exactly once, naming the root the entry is written under.
    assert [line.split("workspace: ")[-1] for line in workspace_lines] == ["~/study/"]
    assert [line.split("path: ")[-1] for line in path_lines] == ["~/study/requests"]

    import yaml

    config_data = yaml.safe_load(config_file.read_text(encoding="utf-8"))

    assert "requests" in config_data["~/study/"]
    assert "requests" not in config_data["~/code/"]


def test_handle_add_command_rejects_depth_before_preview(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An invalid --depth stops before previewing an entry it will not add."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(TWO_ROOT_CONFIG, encoding="utf-8")
    before = config_file.read_text(encoding="utf-8")

    args = argparse.Namespace(
        repo_path="https://github.com/pallets/flask.git",
        url=None,
        override_name=None,
        config=str(config_file),
        workspace_root_path=None,
        depth=0,
        dry_run=False,
        assume_yes=True,
        merge_duplicates=True,
    )

    handle_add_command(args)

    plain = re.sub(r"\x1b\[[0-9;]*m", "", caplog.text)

    assert "--depth must be a positive integer (got 0)" in plain
    assert "Found new repository to import" not in plain
    assert config_file.read_text(encoding="utf-8") == before


def test_handle_add_command_refuses_unparsed_url_revision(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A revision libvcs cannot parse is refused, not recorded in the URL."""
    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(TWO_ROOT_CONFIG, encoding="utf-8")
    before = config_file.read_text(encoding="utf-8")

    args = argparse.Namespace(
        repo_path="https://github.com/pallets/flask.git@v1.0",
        url=None,
        override_name=None,
        config=str(config_file),
        workspace_root_path=None,
        dry_run=False,
        assume_yes=True,
        merge_duplicates=True,
    )

    handle_add_command(args)

    errors = [record for record in caplog.records if record.levelno == logging.ERROR]

    assert len(errors) == 1
    assert "--pin v1.0" in errors[0].getMessage()
    assert config_file.read_text(encoding="utf-8") == before


def test_parse_repo_url_does_not_mistake_userinfo_for_a_revision() -> None:
    """A ``user@host`` prefix is not a revision, even without a pip prefix."""
    parsed = _parse_repo_url("https://user@host/pallets/flask.git")

    assert parsed.name == "flask"
    assert parsed.rev is None
    assert parsed.unparsed_rev is None
    assert parsed.url == "https://user@host/pallets/flask.git"


class ExtractCurrentUrlFixture(t.NamedTuple):
    """Fixture for _extract_current_url derivation cases."""

    test_id: str
    existing_config: object
    expected: str


EXTRACT_CURRENT_URL_FIXTURES: list[ExtractCurrentUrlFixture] = [
    ExtractCurrentUrlFixture(
        test_id="plain-string",
        existing_config="git+https://github.com/user/repo.git",
        expected="git+https://github.com/user/repo.git",
    ),
    ExtractCurrentUrlFixture(
        test_id="dict-repo-key",
        existing_config={"repo": "git+https://github.com/user/repo.git"},
        expected="git+https://github.com/user/repo.git",
    ),
    ExtractCurrentUrlFixture(
        test_id="dict-url-key",
        existing_config={"url": "https://example.com/repo.git"},
        expected="https://example.com/repo.git",
    ),
    ExtractCurrentUrlFixture(
        test_id="dict-url-wins-over-repo",
        existing_config={"repo": "git+ssh://a", "url": "https://b"},
        expected="https://b",
    ),
    ExtractCurrentUrlFixture(
        test_id="dict-empty-values",
        existing_config={"repo": None, "url": None},
        expected="unknown",
    ),
    ExtractCurrentUrlFixture(
        test_id="non-str-non-dict",
        existing_config=42,
        expected="42",
    ),
]


@pytest.mark.parametrize(
    list(ExtractCurrentUrlFixture._fields),
    EXTRACT_CURRENT_URL_FIXTURES,
    ids=[fixture.test_id for fixture in EXTRACT_CURRENT_URL_FIXTURES],
)
def test_extract_current_url(
    test_id: str,
    existing_config: object,
    expected: str,
) -> None:
    """_extract_current_url derives a display URL from any entry shape."""
    assert _extract_current_url(existing_config) == expected


def _strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", text)


def _alias_sandbox(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> pathlib.Path:
    """Isolate HOME, XDG, and cwd in *tmp_path*."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("VCSPULL_NO_PROJECT", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_add_alias_creates_new_or_attaches_preserving_layout_and_key_order(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``add PATH --alias X`` adds a new entry or attaches without reordering."""
    home = _alias_sandbox(tmp_path, monkeypatch)
    caplog.set_level(logging.INFO)

    fresh = home / "work" / "libtmux" / "fresh"
    init_git_repo(fresh, "https://github.com/libtmux/fresh.git")
    cli(["add", str(fresh), "--alias", "libtmux-fresh", "--yes"])
    config_file = home / ".vcspull.yaml"
    loaded = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert loaded["~/work/libtmux/"]["fresh"] == {
        "repo": "git+https://github.com/libtmux/fresh.git",
        "alias": "libtmux-fresh",
    }

    custom_checkout = home / "elsewhere" / "docs"
    write_config(
        config_file,
        "~/work/libtmux/:\n"
        "  z_first: git+https://github.com/libtmux/z.git\n"
        "  custom_key:\n"
        "    repo: git+https://github.com/libtmux/docs.git\n"
        "    path: ~/elsewhere/docs\n"
        "    worktrees:\n"
        "      - {dir: ../wt, tag: v1}\n"
        "  a_last: git+https://github.com/libtmux/a.git\n"
        "~/work/libtmux/:\n"
        "  second_block: git+https://github.com/libtmux/second.git\n",
    )
    cli(["add", str(custom_checkout), "--alias", "libtmux-docs", "--yes"])
    sections = DuplicateAwareConfigReader.load_items(config_file)
    assert len(sections) == 2
    first_section = sections[0][1]
    assert isinstance(first_section, dict)
    assert list(first_section.keys()) == ["z_first", "custom_key", "a_last"]
    assert list(first_section["custom_key"].keys()) == [
        "repo",
        "path",
        "worktrees",
        "alias",
    ]
    assert first_section["custom_key"]["alias"] == "libtmux-docs"
    assert sections[1] == (
        "~/work/libtmux/",
        {"second_block": "git+https://github.com/libtmux/second.git"},
    )


def test_add_alias_replaces_redundant_self_alias_and_refuses_attaching_own_name(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A self-alias counts as no alias on attach; attaching own name is refused."""
    home = _alias_sandbox(tmp_path, monkeypatch)
    config_file = write_config(
        home / ".vcspull.yaml",
        "~/work/libtmux/:\n"
        "  docs:\n"
        "    repo: git+https://github.com/libtmux/docs.git\n"
        "    alias: docs\n",
    )

    def forbid_prompt(_: str = "") -> str:
        msg = "refusal must happen before prompting"
        raise AssertionError(msg)

    # Guard builtins.input so any unexpected confirmation prompt fails immediately.
    monkeypatch.setattr(builtins, "input", forbid_prompt)
    caplog.set_level(logging.INFO)
    with pytest.raises(SystemExit, match="1"):
        cli(["add", str(home / "work" / "libtmux" / "docs"), "--alias", "docs"])
    errors = [
        _strip_ansi(r.getMessage())
        for r in caplog.records
        if r.levelno == logging.ERROR
    ]
    assert any("equals its own name" in err for err in errors)

    caplog.clear()
    cli(
        [
            "add",
            str(home / "work" / "libtmux" / "docs"),
            "--alias",
            "libtmux-docs",
            "--yes",
        ]
    )
    data = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert data["~/work/libtmux/"]["docs"]["alias"] == "libtmux-docs"


def test_add_attach_edits_explicit_unread_file_when_nothing_else_defines_entry(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """``add PATH --alias X -f FILE`` edits an unread file when alone."""
    home = _alias_sandbox(tmp_path, monkeypatch)
    checkout = home / "work" / "libtmux" / "docs"
    outside = write_config(
        home / "outside.yaml",
        "~/work/libtmux/:\n  docs: git+https://github.com/libtmux/docs.git\n",
    )
    cli(
        [
            "add",
            str(checkout),
            "--alias",
            "libtmux-docs",
            "--file",
            str(outside),
            "--yes",
        ]
    )
    outside_data = yaml.safe_load(outside.read_text(encoding="utf-8"))
    assert outside_data["~/work/libtmux/"]["docs"]["alias"] == "libtmux-docs"


class AttachRefusalCase(t.NamedTuple):
    """Attach refusal scenario and expected pre-prompt error substring."""

    test_id: str
    setup_kind: str
    cli_extra: list[str]
    expected_error: str


ATTACH_REFUSAL_CASES: list[AttachRefusalCase] = [
    AttachRefusalCase(
        "two-entries-reach-directory",
        "two_entries",
        [],
        "2 entries are configured for the directory",
    ),
    AttachRefusalCase(
        "dash-f-loses-in-user-dir",
        "losing_f",
        [],
        "not the one in ~/.config/vcspull/a.yaml",
    ),
    AttachRefusalCase(
        "dash-f-outer-project-loses-to-inner-project",
        "losing_outer_project_f",
        [],
        (
            "~/work/inner/.vcspull.yaml (project scope)), "
            "not the one in ~/work/.vcspull.yaml"
        ),
    ),
    AttachRefusalCase(
        "dash-f-empty-in-stack-dotfile-names-winner",
        "empty_dotfile_f",
        [],
        (
            "~/.config/vcspull/a.yaml (user scope)) defines the checkout, "
            "not ~/.vcspull.yaml"
        ),
    ),
    AttachRefusalCase(
        "dash-f-unread-while-stack-defines-entry",
        "unread_f_with_stack",
        [],
        "is not a file vcspull reads for this directory",
    ),
    AttachRefusalCase(
        "project-only-without-dash-f",
        "project_only",
        [],
        "not in one of your own config files; pass -f",
    ),
    AttachRefusalCase(
        "entry-already-has-different-alias",
        "existing_alias",
        [],
        "already has the alias 'old-docs'",
    ),
    AttachRefusalCase(
        "explicit-outside-file-reports-explicit-scope",
        "existing_alias_explicit_outside",
        [],
        "~/outside.yaml (explicit scope)",
    ),
    AttachRefusalCase(
        "entry-is-pinned",
        "pinned",
        [],
        "the entry is pinned; a pin protects it from every vcspull writer",
    ),
    AttachRefusalCase(
        "flag-pin",
        "simple",
        ["--pin", "v1.0"],
        "--pin would change the entry",
    ),
    AttachRefusalCase(
        "flag-depth",
        "simple",
        ["--depth", "3"],
        "--depth would change the entry",
    ),
    AttachRefusalCase(
        "flag-shallow",
        "simple",
        ["--shallow"],
        "--shallow would change the entry",
    ),
    AttachRefusalCase(
        "flag-name",
        "simple",
        ["--name", "renamed"],
        "drop --name",
    ),
    AttachRefusalCase(
        "flag-workspace",
        "simple",
        ["-w", "~/other"],
        "-w/--workspace has no effect on an attach",
    ),
    AttachRefusalCase(
        "flag-different-url",
        "simple",
        ["--url", "https://github.com/example/fork.git"],
        "has the URL git+https://github.com/libtmux/docs.git",
    ),
]


@pytest.mark.parametrize(
    list(AttachRefusalCase._fields),
    ATTACH_REFUSAL_CASES,
    ids=[case.test_id for case in ATTACH_REFUSAL_CASES],
)
def test_add_attach_refusal_matrix_before_prompt(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    test_id: str,
    setup_kind: str,
    cli_extra: list[str],
    expected_error: str,
) -> None:
    """Every ambiguous or mutating attach is refused before asking any question."""
    home = _alias_sandbox(tmp_path, monkeypatch)
    checkout = home / "work" / "libtmux" / "docs"
    url = "git+https://github.com/libtmux/docs.git"
    dash_f: list[str] = []
    watched: list[pathlib.Path] = []

    if setup_kind == "two_entries":
        f = write_config(
            home / ".vcspull.yaml",
            f"~/work/libtmux/:\n  docs: {url}\n"
            f"~/other/:\n  via_path:\n    repo: {url}\n    path: {checkout}\n",
        )
        watched.append(f)
    elif setup_kind == "losing_f":
        cfg_dir = home / ".config" / "vcspull"
        cfg_dir.mkdir(parents=True)
        a_file = write_config(cfg_dir / "a.yaml", f"~/work/libtmux/:\n  docs: {url}\n")
        b_file = write_config(cfg_dir / "b.yaml", f"~/work/libtmux/:\n  docs: {url}\n")
        dash_f = ["-f", str(a_file)]
        watched.extend([a_file, b_file])
    elif setup_kind == "losing_outer_project_f":
        inner = home / "work" / "inner"
        inner.mkdir(parents=True)
        outer_cfg = write_config(
            home / "work" / ".vcspull.yaml",
            f"~/work/inner/libtmux/:\n  docs: {url}\n",
        )
        inner_cfg = write_config(
            inner / ".vcspull.yaml",
            f"./libtmux/:\n  docs: {url}\n",
        )
        checkout = inner / "libtmux" / "docs"
        monkeypatch.chdir(inner)
        dash_f = ["-f", str(outer_cfg)]
        watched.extend([outer_cfg, inner_cfg])
    elif setup_kind == "empty_dotfile_f":
        cfg_dir = home / ".config" / "vcspull"
        cfg_dir.mkdir(parents=True)
        a_file = write_config(cfg_dir / "a.yaml", f"~/work/libtmux/:\n  docs: {url}\n")
        dotfile = write_config(home / ".vcspull.yaml", "{}\n")
        dash_f = ["-f", str(dotfile)]
        watched.extend([a_file, dotfile])
    elif setup_kind == "unread_f_with_stack":
        dotfile = write_config(
            home / ".vcspull.yaml", f"~/work/libtmux/:\n  docs: {url}\n"
        )
        outside = write_config(
            home / "outside.yaml", f"~/work/libtmux/:\n  docs: {url}\n"
        )
        dash_f = ["-f", str(outside)]
        watched.extend([dotfile, outside])
    elif setup_kind == "project_only":
        proj = home / "work" / "libtmux"
        proj.mkdir(parents=True)
        proj_cfg = write_config(proj / ".vcspull.yaml", f"./:\n  docs: {url}\n")
        monkeypatch.chdir(proj)
        watched.append(proj_cfg)
    elif setup_kind == "existing_alias":
        f = write_config(
            home / ".vcspull.yaml",
            f"~/work/libtmux/:\n  docs:\n    repo: {url}\n    alias: old-docs\n",
        )
        watched.append(f)
    elif setup_kind == "existing_alias_explicit_outside":
        outside = write_config(
            home / "outside.yaml",
            f"~/work/libtmux/:\n  docs:\n    repo: {url}\n    alias: old-docs\n",
        )
        dash_f = ["-f", str(outside)]
        watched.append(outside)
    elif setup_kind == "pinned":
        f = write_config(
            home / ".vcspull.yaml",
            f"~/work/libtmux/:\n  docs:\n    repo: {url}\n    pin: true\n",
        )
        watched.append(f)
    else:
        f = write_config(home / ".vcspull.yaml", f"~/work/libtmux/:\n  docs: {url}\n")
        watched.append(f)

    snapshots = {p: p.read_text(encoding="utf-8") for p in watched}

    def forbid_prompt(_: str = "") -> str:
        msg = f"case {test_id} must not prompt"
        raise AssertionError(msg)

    # Guard builtins.input to prove refusal happens before asking any question.
    monkeypatch.setattr(builtins, "input", forbid_prompt)
    caplog.set_level(logging.INFO)
    with pytest.raises(SystemExit, match="1"):
        cli(["add", str(checkout), "--alias", "libtmux-docs", *dash_f, *cli_extra])

    errors = [
        _strip_ansi(r.getMessage())
        for r in caplog.records
        if r.levelno == logging.ERROR
    ]
    assert len(errors) == 1
    assert expected_error in errors[0]
    for p, content in snapshots.items():
        assert p.read_text(encoding="utf-8") == content


def test_add_attach_same_alias_again_is_not_an_error(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A script can run the same ``add --alias`` twice."""
    home = _alias_sandbox(tmp_path, monkeypatch)
    caplog.set_level(logging.INFO)
    config_file = write_config(
        home / ".vcspull.yaml",
        "~/work/libtmux/:\n  docs: git+https://github.com/libtmux/docs.git\n",
    )
    command = [
        "add",
        str(home / "work" / "libtmux" / "docs"),
        "--alias",
        "libtmux-docs",
    ]
    cli([*command, "--yes"])
    before = config_file.read_text(encoding="utf-8")
    assert "alias: libtmux-docs" in before

    cli(command)
    assert "'docs' already has the alias 'libtmux-docs'." in caplog.text
    assert config_file.read_text(encoding="utf-8") == before


def test_add_attach_reload_loader_gate_before_prompt(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An attach renders and reloads before prompting, refusing if entries shift."""
    home = _alias_sandbox(tmp_path, monkeypatch)
    config_file = write_config(
        home / ".vcspull.yaml",
        "~/work/:\n"
        "  z:\n    repo: git+https://example.com/z.git\n    name: dup\n"
        "  a:\n    repo: git+https://example.com/a.git\n    name: dup\n"
        "  docs: git+https://example.com/docs.git\n",
    )
    before = config_file.read_text(encoding="utf-8")

    def sorted_render(
        path: pathlib.Path,
        items: t.Sequence[tuple[str, object]],
        **kwargs: t.Any,
    ) -> str:
        kwargs["sort_keys"] = True
        return render_config_items(path, items, **kwargs)

    def forbid_prompt(_: str = "") -> str:
        msg = "unsafe reload verification must fail before prompting"
        raise AssertionError(msg)

    # Force key sorting in render_config_items so 'a' overtakes 'z' for 'dup'.
    mocker.patch.object(add_module, "render_config_items", side_effect=sorted_render)
    # Guard builtins.input so a late check after prompting fails the test.
    monkeypatch.setattr(builtins, "input", forbid_prompt)
    caplog.set_level(logging.INFO)
    with pytest.raises(SystemExit, match="1"):
        cli(["add", str(home / "work" / "docs"), "--alias", "libtmux-docs"])

    errors = [
        _strip_ansi(r.getMessage())
        for r in caplog.records
        if r.levelno == logging.ERROR
    ]
    assert len(errors) == 1
    assert (
        "writing it back would change another entry ('dup' at '~/work/dup')"
        in errors[0]
    )
    assert config_file.read_text(encoding="utf-8") == before


def test_add_with_alias_refuses_shared_handle_and_warns_on_project_holder(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``add --alias`` enforces post-merge handle collisions and in-target checks."""
    home = _alias_sandbox(tmp_path, monkeypatch)
    cfg_dir = home / ".config" / "vcspull"
    cfg_dir.mkdir(parents=True)
    write_config(
        cfg_dir / "other.yaml",
        "~/study/:\n"
        "  manual:\n"
        "    repo: git+https://example.com/manual.git\n"
        "    alias: taken-handle\n"
        "~/work/:\n"
        "  overridden:\n"
        "    repo: git+https://example.com/old.git\n"
        "    alias: lost-handle\n",
    )
    dotfile = write_config(
        home / ".vcspull.yaml",
        "~/work/:\n"
        "  overridden: git+https://example.com/new.git\n"
        "~/proj/:\n"
        "  protected_entry:\n"
        "    repo: git+https://example.com/protected.git\n"
        "    alias: kept-user-alias\n",
    )
    dotfile_before = dotfile.read_text(encoding="utf-8")
    project = home / "proj"
    project.mkdir()
    write_config(
        project / ".vcspull.yaml",
        "./:\n"
        "  inside:\n"
        "    repo: git+https://example.com/inside.git\n"
        "    alias: proj-handle\n"
        "  protected_entry:\n"
        "    repo: git+https://example.com/protected-fork.git\n"
        "    alias: ignored-proj-alias\n",
    )
    monkeypatch.chdir(project)

    repo_dir = home / "work" / "docs"
    init_git_repo(repo_dir, "https://github.com/libtmux/docs.git")

    def forbid_prompt(_: str = "") -> str:
        msg = "shared-handle refusal must happen before prompting"
        raise AssertionError(msg)

    # Guard builtins.input so pre-prompt refusals never reach confirmation.
    monkeypatch.setattr(builtins, "input", forbid_prompt)
    caplog.set_level(logging.INFO)
    with pytest.raises(SystemExit, match="1"):
        cli(["add", str(repo_dir), "--alias", "taken-handle"])
    errors = [
        _strip_ansi(r.getMessage())
        for r in caplog.records
        if r.levelno == logging.ERROR
    ]
    assert len(errors) == 1
    assert "equals the alias of '~/study/manual'" in errors[0]
    assert dotfile.read_text(encoding="utf-8") == dotfile_before

    # Explicit -f inside cwd (./myrepos.yaml) must also refuse in-file collisions.
    local_manifest = write_config(
        project / "myrepos.yaml",
        "~/work/:\n"
        "  first:\n"
        "    repo: git+https://example.com/first.git\n"
        "    alias: local-dup\n",
    )
    caplog.clear()
    with pytest.raises(SystemExit, match="1"):
        cli(["add", str(repo_dir), "--alias", "local-dup", "-f", str(local_manifest)])
    local_errors = [
        _strip_ansi(r.getMessage())
        for r in caplog.records
        if r.levelno == logging.ERROR
    ]
    assert len(local_errors) == 1
    assert "myrepos.yaml (explicit scope)" in local_errors[0]

    # Overridden alias 'lost-handle' and ignored project alias 'ignored-proj-alias'
    # are not held by any effective entry, so reusing them succeeds cleanly.
    reusable_dir = home / "work" / "reusable"
    init_git_repo(reusable_dir, "https://github.com/libtmux/reusable.git")
    caplog.clear()
    cli(["add", str(reusable_dir), "--alias", "lost-handle", "--yes"])
    reusable_dir_two = home / "work" / "reusable2"
    init_git_repo(reusable_dir_two, "https://github.com/libtmux/reusable2.git")
    cli(["add", str(reusable_dir_two), "--alias", "ignored-proj-alias", "--yes"])
    assert [
        r for r in caplog.records if r.levelno in (logging.WARNING, logging.ERROR)
    ] == []

    caplog.clear()
    cli(["add", str(repo_dir), "--alias", "proj-handle", "--yes"])
    warnings = [
        _strip_ansi(r.getMessage())
        for r in caplog.records
        if r.levelno == logging.WARNING
    ]
    assert any(
        "the handle will select both from inside that project" in w for w in warnings
    )
    written = yaml.safe_load((home / ".vcspull.yaml").read_text(encoding="utf-8"))
    assert written["~/work/"]["docs"]["alias"] == "proj-handle"


def test_add_url_mode_with_alias_and_interactive_workspace_mismatch_refusal(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """URL-mode ``add --alias`` records new entries and refuses URL mismatches."""
    home = _alias_sandbox(tmp_path, monkeypatch)
    config_file = write_config(
        home / ".vcspull.yaml",
        "~/code/:\n"
        "  existing: git+https://github.com/example/existing.git\n"
        "~/study/:\n"
        "  flask: git+https://github.com/example/fork-flask.git\n",
    )

    # Simulate selecting workspace #2 ('~/study/') interactively where 'flask'
    # already exists with a different URL.
    monkeypatch.setattr(
        "sys.stdin", type("FakeTTY", (), {"isatty": lambda self: True})()
    )
    monkeypatch.setattr(builtins, "input", lambda _prompt="": "2")
    caplog.set_level(logging.INFO)
    with pytest.raises(SystemExit, match="1"):
        cli(["add", "https://github.com/pallets/flask.git", "--alias", "pallets-flask"])
    errors = [
        _strip_ansi(r.getMessage())
        for r in caplog.records
        if r.levelno == logging.ERROR
    ]
    assert any(
        "has the URL git+https://github.com/example/fork-flask.git" in e for e in errors
    )

    caplog.clear()
    cli(
        [
            "add",
            "https://github.com/pallets/click.git",
            "--workspace",
            "~/code/",
            "--alias",
            "pallets-click",
            "--yes",
        ]
    )
    written = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert written["~/code/"]["click"] == {
        "repo": "git+https://github.com/pallets/click.git",
        "alias": "pallets-click",
    }


def test_plain_add_without_alias_skips_alias_checks(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """Without ``--alias``, ``vcspull add`` writes without checking existing aliases."""
    home = _alias_sandbox(tmp_path, monkeypatch)
    config_file = write_config(
        home / ".vcspull.yaml",
        "~/work/libtmux/:\n"
        "  docs:\n"
        "    repo: git+https://github.com/libtmux/docs.git\n"
        "    alias: libtmux-docs\n",
    )
    plain_repo = home / "study" / "libtmux-docs"
    init_git_repo(plain_repo, "https://github.com/example/other.git")
    cli(["add", str(plain_repo), "--yes"])
    written = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert written["~/work/libtmux/"]["docs"]["alias"] == "libtmux-docs"
    assert written["~/study/"]["libtmux-docs"] == {
        "repo": "git+https://github.com/example/other.git"
    }


def test_handle_add_command_bounds_large_workspace_menu_and_expands_on_question(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """--yes skips the menu; interactive >10 roots caps at 10 and '?' expands all."""
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    config_file = tmp_path / ".vcspull.yaml"
    many_roots = {
        f"~/ws-{idx:02d}/": {f"r{idx}": f"git+https://example.com/r{idx}.git"}
        for idx in range(1, 15)
    }
    write_config(config_file, yaml.safe_dump(many_roots))

    # --yes skips the workspace menu.
    yes_args = argparse.Namespace(
        repo_path="https://github.com/pallets/flask.git",
        url=None,
        override_name=None,
        config=None,
        workspace_root_path=None,
        dry_run=False,
        assume_yes=True,
        merge_duplicates=True,
    )
    handle_add_command(yes_args)
    yes_messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "workspace roots in" not in yes_messages
    saved = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert "flask" in saved["~/ws-01/"]

    caplog.clear()
    prompts: list[str] = []
    responses = iter(["?", "14"])

    def _fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return next(responses)

    # Mock stdin as a TTY alongside builtins.input to drive '?' expansion.
    monkeypatch.setattr(
        "sys.stdin", type("FakeTTY", (), {"isatty": lambda self: True})()
    )
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", _fake_input)
    interactive_args = argparse.Namespace(
        repo_path="https://github.com/pallets/click.git",
        url=None,
        override_name=None,
        config=None,
        workspace_root_path=None,
        dry_run=False,
        assume_yes=False,
        merge_duplicates=True,
    )
    handle_add_command(interactive_args)
    plain = re.sub(
        r"\x1b\[[0-9;]*m",
        "",
        "\n".join(record.getMessage() for record in caplog.records),
    )
    assert "and 4 more workspace roots (enter '?' to list all)" in plain
    assert plain.count("1) ~/ws-01/") == 1
    assert "14) ~/ws-14/" in plain
    assert "[y/N/1-14/?]" in prompts[0]
    assert "[y/N/1-14]" in prompts[1]
    saved_after = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert "click" in saved_after["~/ws-14/"]


def test_add_respects_no_color_and_non_tty_stdin(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Suppress ANSI under ``NO_COLOR`` and refuse non-TTY ``add`` prompts."""
    from vcspull.cli import cli

    caplog.set_level(logging.INFO)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    repo_path = tmp_path / "code" / "demo-repo"
    init_git_repo(repo_path, "https://github.com/example/demo-repo.git")
    config_file = tmp_path / ".vcspull.yaml"

    prompts: list[str] = []

    def _capture_prompt(prompt: str) -> str:
        prompts.append(prompt)
        return "n"

    # Mock TTY stdin/stdout with NO_COLOR=1 to verify zero ANSI escapes leak.
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(
        "sys.stdin", type("FakeTTY", (), {"isatty": lambda self: True})()
    )
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", _capture_prompt)

    cli(["add", str(repo_path), "--file", str(config_file)])

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "\x1b[" not in logged
    assert len(prompts) == 1
    assert "\x1b[" not in prompts[0]
    assert not config_file.exists()

    # --color never also suppresses ANSI when NO_COLOR is unset on a TTY.
    monkeypatch.delenv("NO_COLOR", raising=False)
    caplog.clear()
    prompts.clear()
    cli(["add", str(repo_path), "--file", str(config_file), "--color", "never"])
    assert "\x1b[" not in "\n".join(record.getMessage() for record in caplog.records)
    assert "\x1b[" not in prompts[0]

    # Non-TTY stdin without --yes must fail cleanly without calling input().
    monkeypatch.setenv("NO_COLOR", "1")
    caplog.clear()

    def _forbid_input(_prompt: str = "") -> str:
        msg = "input() must not be called when stdin is not a TTY"
        raise AssertionError(msg)

    monkeypatch.setattr(
        "sys.stdin", type("FakeNonTTY", (), {"isatty": lambda self: False})()
    )
    monkeypatch.setattr("builtins.input", _forbid_input)

    with pytest.raises(SystemExit) as excinfo:
        cli(["add", str(repo_path), "--file", str(config_file)])

    assert excinfo.value.code == 1
    assert "\x1b[" not in "\n".join(record.getMessage() for record in caplog.records)
    assert not config_file.exists()
