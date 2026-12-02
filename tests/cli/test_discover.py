"""Tests for vcspull discover command."""

from __future__ import annotations

import logging
import pathlib
import re
import subprocess
import typing as t

import pytest
import yaml

from tests.helpers import write_config
from vcspull._internal.config_reader import DuplicateAwareConfigReader
from vcspull._internal.private_path import PrivatePath
from vcspull._internal.scopes import ConfigScope, classify_scope
from vcspull.cli import cli
from vcspull.cli.discover import discover_repos
from vcspull.config import save_config_yaml

if t.TYPE_CHECKING:
    from _pytest.monkeypatch import MonkeyPatch
    from syrupy.assertion import SnapshotAssertion


def init_git_repo(repo_path: pathlib.Path, remote_url: str) -> None:
    """Initialize a git repository with a remote."""
    repo_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", remote_url],
        cwd=repo_path,
        check=True,
        capture_output=True,
    )


class DiscoverFixture(t.NamedTuple):
    """Fixture for discover test cases."""

    test_id: str
    repos_to_create: list[tuple[str, str]]  # (name, remote_url)
    recursive: bool
    workspace_override: str | None
    dry_run: bool
    yes: bool
    expected_repo_count: int
    config_relpath: str | None
    preexisting_config: dict[str, object] | None
    user_input: str | None
    expected_workspace_labels: set[str] | None
    merge_duplicates: bool
    preexisting_yaml: str | None
    pin: str | None = None
    shallow: bool = False
    depth: int | None = None


DISCOVER_FIXTURES: list[DiscoverFixture] = [
    DiscoverFixture(
        test_id="discover-single-level",
        repos_to_create=[
            ("repo1", "git+https://github.com/user/repo1.git"),
            ("repo2", "git+https://github.com/user/repo2.git"),
        ],
        recursive=False,
        workspace_override=None,
        dry_run=False,
        yes=True,
        expected_repo_count=2,
        config_relpath=".vcspull.yaml",
        preexisting_config=None,
        user_input=None,
        expected_workspace_labels={"~/code/"},
        merge_duplicates=True,
        preexisting_yaml=None,
    ),
    DiscoverFixture(
        test_id="discover-recursive",
        repos_to_create=[
            ("repo1", "git+https://github.com/user/repo1.git"),
            ("subdir/repo2", "git+https://github.com/user/repo2.git"),
            ("subdir/nested/repo3", "git+https://github.com/user/repo3.git"),
        ],
        recursive=True,
        workspace_override=None,
        dry_run=False,
        yes=True,
        expected_repo_count=3,
        config_relpath=".vcspull.yaml",
        preexisting_config=None,
        user_input=None,
        expected_workspace_labels={
            "~/code/",
            "~/code/subdir/",
            "~/code/subdir/nested/",
        },
        merge_duplicates=True,
        preexisting_yaml=None,
    ),
    DiscoverFixture(
        test_id="discover-dry-run",
        repos_to_create=[
            ("repo1", "git+https://github.com/user/repo1.git"),
        ],
        recursive=False,
        workspace_override=None,
        dry_run=True,
        yes=True,
        expected_repo_count=0,  # Nothing written in dry-run
        config_relpath=".vcspull.yaml",
        preexisting_config=None,
        user_input=None,
        expected_workspace_labels=None,
        merge_duplicates=True,
        preexisting_yaml=None,
    ),
    DiscoverFixture(
        test_id="discover-default-config",
        repos_to_create=[
            ("repo1", "git+https://github.com/user/repo1.git"),
        ],
        recursive=False,
        workspace_override=None,
        dry_run=False,
        yes=True,
        expected_repo_count=1,
        config_relpath=None,
        preexisting_config=None,
        user_input=None,
        expected_workspace_labels={"~/code/"},
        merge_duplicates=True,
        preexisting_yaml=None,
    ),
    DiscoverFixture(
        test_id="discover-workspace-normalization",
        repos_to_create=[
            ("repo1", "git+https://github.com/user/repo1.git"),
        ],
        recursive=False,
        workspace_override=None,
        dry_run=False,
        yes=True,
        expected_repo_count=2,
        config_relpath=".vcspull.yaml",
        preexisting_config={
            "~/code": {
                "existing": {"repo": "git+https://github.com/user/existing.git"},
            },
        },
        user_input=None,
        expected_workspace_labels={"~/code/"},
        merge_duplicates=True,
        preexisting_yaml=None,
    ),
    DiscoverFixture(
        test_id="discover-interactive-confirm",
        repos_to_create=[
            ("repo1", "git+https://github.com/user/repo1.git"),
        ],
        recursive=False,
        workspace_override=None,
        dry_run=False,
        yes=False,
        expected_repo_count=1,
        config_relpath=".vcspull.yaml",
        preexisting_config=None,
        user_input="y",
        expected_workspace_labels={"~/code/"},
        merge_duplicates=True,
        preexisting_yaml=None,
    ),
    DiscoverFixture(
        test_id="discover-interactive-abort",
        repos_to_create=[
            ("repo1", "git+https://github.com/user/repo1.git"),
        ],
        recursive=False,
        workspace_override=None,
        dry_run=False,
        yes=False,
        expected_repo_count=0,
        config_relpath=".vcspull.yaml",
        preexisting_config=None,
        user_input="n",
        expected_workspace_labels=None,
        merge_duplicates=True,
        preexisting_yaml=None,
    ),
    DiscoverFixture(
        test_id="discover-no-merge",
        repos_to_create=[
            ("repo3", "git+https://github.com/user/repo3.git"),
        ],
        recursive=False,
        workspace_override=None,
        dry_run=False,
        yes=True,
        expected_repo_count=2,
        config_relpath=".vcspull.yaml",
        preexisting_config=None,
        user_input=None,
        expected_workspace_labels={"~/code/"},
        merge_duplicates=False,
        preexisting_yaml="""
~/code/:
  repo1:
    repo: git+https://example.com/repo1.git
~/code/:
  repo2:
    repo: git+https://example.com/repo2.git
""",
    ),
    DiscoverFixture(
        test_id="pin-rev-recorded",
        repos_to_create=[
            ("repo1", "git+https://github.com/user/repo1.git"),
            ("repo2", "git+https://github.com/user/repo2.git"),
        ],
        recursive=False,
        workspace_override=None,
        dry_run=False,
        yes=True,
        expected_repo_count=2,
        config_relpath=".vcspull.yaml",
        preexisting_config=None,
        user_input=None,
        expected_workspace_labels={"~/code/"},
        merge_duplicates=True,
        preexisting_yaml=None,
        pin="v2.0.0",
    ),
    DiscoverFixture(
        test_id="shallow-forced",
        repos_to_create=[
            ("repo1", "git+https://github.com/user/repo1.git"),
        ],
        recursive=False,
        workspace_override=None,
        dry_run=False,
        yes=True,
        expected_repo_count=1,
        config_relpath=".vcspull.yaml",
        preexisting_config=None,
        user_input=None,
        expected_workspace_labels={"~/code/"},
        merge_duplicates=True,
        preexisting_yaml=None,
        shallow=True,
    ),
    DiscoverFixture(
        test_id="depth-forced",
        repos_to_create=[
            ("repo1", "git+https://github.com/user/repo1.git"),
        ],
        recursive=False,
        workspace_override=None,
        dry_run=False,
        yes=True,
        expected_repo_count=1,
        config_relpath=".vcspull.yaml",
        preexisting_config=None,
        user_input=None,
        expected_workspace_labels={"~/code/"},
        merge_duplicates=True,
        preexisting_yaml=None,
        depth=50,
    ),
]


class ConfigScopeFixture(t.NamedTuple):
    """Fixture describing config scope classification scenarios."""

    test_id: str
    config_template: str
    cwd_template: str
    env: dict[str, str]
    expected_scope: ConfigScope


CONFIG_SCOPE_FIXTURES: list[ConfigScopeFixture] = [
    ConfigScopeFixture(
        test_id="scope-user-home-default",
        config_template="{home}/.vcspull.yaml",
        cwd_template="{home}",
        env={},
        expected_scope="user",
    ),
    ConfigScopeFixture(
        test_id="scope-user-xdg-home",
        config_template="{xdg_home}/vcspull/personal.yaml",
        cwd_template="{home}",
        env={"XDG_CONFIG_HOME": "{xdg_home}"},
        expected_scope="user",
    ),
    ConfigScopeFixture(
        test_id="scope-system-xdg-dirs",
        config_template="{xdg_system}/vcspull/system.yaml",
        cwd_template="{home}",
        env={"XDG_CONFIG_DIRS": "{xdg_system}"},
        expected_scope="system",
    ),
    ConfigScopeFixture(
        test_id="scope-project-relative",
        config_template="{project}/.vcspull.yaml",
        cwd_template="{project}",
        env={},
        expected_scope="project",
    ),
    ConfigScopeFixture(
        test_id="scope-external-file",
        config_template="{external}/configs/custom.yaml",
        cwd_template="{project}",
        env={},
        expected_scope="external",
    ),
]


class DiscoverLoadEdgeFixture(t.NamedTuple):
    """Fixture describing discover configuration loading edge cases."""

    test_id: str
    mode: t.Literal["multi_home", "non_dict", "exception"]
    expected_log_fragment: str


DISCOVER_LOAD_EDGE_FIXTURES: list[DiscoverLoadEdgeFixture] = [
    DiscoverLoadEdgeFixture(
        test_id="multiple-home-configs",
        mode="multi_home",
        expected_log_fragment="Multiple home_config files found",
    ),
    DiscoverLoadEdgeFixture(
        test_id="non-dict-config",
        mode="non_dict",
        expected_log_fragment="is not a valid YAML dictionary",
    ),
    DiscoverLoadEdgeFixture(
        test_id="config-reader-exception",
        mode="exception",
        expected_log_fragment="Error loading YAML",
    ),
]


class DiscoverNormalizationFixture(t.NamedTuple):
    """Fixture for normalization-only save branches."""

    test_id: str
    preexisting_config: dict[str, dict[str, dict[str, str]]]
    expected_workspace_label: str


DISCOVER_NORMALIZATION_FIXTURES: list[DiscoverNormalizationFixture] = [
    DiscoverNormalizationFixture(
        test_id="normalizes-and-saves-existing",
        preexisting_config={
            "~/code": {
                "existing-repo": {"repo": "git+https://example.com/existing.git"},
            },
        },
        expected_workspace_label="~/code/",
    ),
]


class DiscoverInvalidWorkspaceFixture(t.NamedTuple):
    """Fixture describing non-dict workspace entries."""

    test_id: str
    workspace_section: list[str]
    expected_warning: str


DISCOVER_INVALID_WORKSPACE_FIXTURES: list[DiscoverInvalidWorkspaceFixture] = [
    DiscoverInvalidWorkspaceFixture(
        test_id="non-dict-workspace-entry",
        workspace_section=[],
        expected_warning="Workspace root",
    ),
]


class DiscoverExistingSummaryFixture(t.NamedTuple):
    """Fixture asserting existing repository summary messaging."""

    test_id: str
    repo_count: int
    expected_log_fragment: str


DISCOVER_EXISTING_SUMMARY_FIXTURES: list[DiscoverExistingSummaryFixture] = [
    DiscoverExistingSummaryFixture(
        test_id="existing-summary-detailed",
        repo_count=3,
        expected_log_fragment="Found 3 existing repositories in configuration:",
    ),
    DiscoverExistingSummaryFixture(
        test_id="existing-summary-aggregate",
        repo_count=6,
        expected_log_fragment="Found 6 existing repositories already in configuration.",
    ),
]


@pytest.mark.parametrize(
    list(DiscoverFixture._fields),
    DISCOVER_FIXTURES,
    ids=[fixture.test_id for fixture in DISCOVER_FIXTURES],
)
def test_discover_repos(
    test_id: str,
    repos_to_create: list[tuple[str, str]],
    recursive: bool,
    workspace_override: str | None,
    dry_run: bool,
    yes: bool,
    expected_repo_count: int,
    config_relpath: str | None,
    preexisting_config: dict[str, object] | None,
    user_input: str | None,
    expected_workspace_labels: set[str] | None,
    merge_duplicates: bool,
    preexisting_yaml: str | None,
    pin: str | None,
    shallow: bool,
    depth: int | None,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    snapshot: SnapshotAssertion,
) -> None:
    """Test discovering repositories from filesystem."""
    import logging

    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    scan_dir = tmp_path / "code"
    scan_dir.mkdir()

    # Create git repos
    for repo_name, remote_url in repos_to_create:
        repo_path = scan_dir / repo_name
        init_git_repo(repo_path, remote_url)

    if config_relpath is None:
        target_config_file = tmp_path / ".vcspull.yaml"
        config_argument = None
    else:
        target_config_file = tmp_path / config_relpath
        target_config_file.parent.mkdir(parents=True, exist_ok=True)
        config_argument = str(target_config_file)

    if preexisting_yaml is not None:
        target_config_file.write_text(preexisting_yaml, encoding="utf-8")
    elif preexisting_config is not None:
        import yaml

        target_config_file.write_text(
            yaml.dump(preexisting_config),
            encoding="utf-8",
        )

    if user_input is not None:
        # Mock stdin as a TTY alongside builtins.input so interactive prompts run.
        monkeypatch.setattr(
            "sys.stdin", type("FakeTTY", (), {"isatty": lambda self: True})()
        )
        monkeypatch.setattr("builtins.input", lambda _: user_input)

    # Run discover
    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=config_argument,
        recursive=recursive,
        workspace_root_override=workspace_override,
        yes=yes,
        dry_run=dry_run,
        merge_duplicates=merge_duplicates,
        rev=pin,
        shallow=shallow,
        depth=depth,
    )

    if preexisting_yaml is not None or not merge_duplicates:
        normalized_log = caplog.text.replace(str(target_config_file), "<config>")
        normalized_log = normalized_log.replace(
            str(PrivatePath(target_config_file)),
            "<config>",
        )
        normalized_log = re.sub(
            r"discover\.py:\d+",
            "discover.py:<line>",
            normalized_log,
        )
        snapshot.assert_match({"test_id": test_id, "log": normalized_log})

    if dry_run:
        # In dry-run mode, config file should not be created/modified
        if expected_repo_count == 0:
            assert "Dry run complete" in caplog.text
        return

    # Check config file was created and has expected repos
    if expected_repo_count > 0:
        assert target_config_file.exists()

        import yaml

        with target_config_file.open() as f:
            config = yaml.safe_load(f)

        if expected_workspace_labels is not None:
            assert set(config.keys()) == expected_workspace_labels

        # Count repos in config
        total_repos = sum(
            len(repos) for repos in config.values() if isinstance(repos, dict)
        )
        assert total_repos == expected_repo_count, (
            f"Expected {expected_repo_count} repos, got {total_repos}"
        )

        persisted_entries = [
            entry
            for repos in config.values()
            if isinstance(repos, dict)
            for entry in repos.values()
            if isinstance(entry, dict)
        ]
        if pin is not None:
            assert all(
                entry.get("working_copy", {}).get("rev") == pin
                for entry in persisted_entries
            )
        if shallow:
            assert all(
                entry.get("git", {}).get("depth") == 1 for entry in persisted_entries
            )
        if depth is not None:
            assert all(
                entry.get("git", {}).get("depth") == depth
                for entry in persisted_entries
            )


def test_discover_no_merge_keeps_every_repeated_section(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """``discover --no-merge`` adds a repository without dropping a section."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    for name in ("first", "last", "new"):
        init_git_repo(tmp_path / "code" / name, f"git+https://example.com/{name}.git")
    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(
        """~/code/:
  first: git+https://example.com/first.git
~/code/:
  last: git+https://example.com/last.git
""",
        encoding="utf-8",
    )

    cli(["discover", "code", "--file", str(config_file), "--yes", "--no-merge"])

    assert DuplicateAwareConfigReader.load_items(config_file) == [
        ("~/code/", {"first": "git+https://example.com/first.git"}),
        (
            "~/code/",
            {
                "last": "git+https://example.com/last.git",
                "new": {"repo": "git+https://example.com/new.git"},
            },
        ),
    ]


class DiscoverNestedFixture(t.NamedTuple):
    """Fixture for recursive scans of ``~/code``, which holds ``python/flask``."""

    test_id: str
    config: str
    extra_args: list[str]
    expected: dict[str, dict[str, object]]


_FLASK = "git+https://github.com/pallets/flask.git"

DISCOVER_NESTED_FIXTURES: list[DiscoverNestedFixture] = [
    DiscoverNestedFixture(
        test_id="recorded-under-its-own-directory",
        config="",
        extra_args=[],
        expected={"~/code/python/": {"flask": {"repo": _FLASK}}},
    ),
    DiscoverNestedFixture(
        test_id="already-configured",
        config=f"~/code/python/:\n  flask: {_FLASK}\n",
        extra_args=[],
        expected={"~/code/python/": {"flask": _FLASK}},
    ),
    DiscoverNestedFixture(
        test_id="already-configured-through-path",
        config=(
            f"~/work/:\n  web:\n    repo: {_FLASK}\n    path: ~/code/python/flask\n"
        ),
        extra_args=[],
        expected={"~/work/": {"web": {"repo": _FLASK, "path": "~/code/python/flask"}}},
    ),
    DiscoverNestedFixture(
        test_id="workspace-overrides",
        config="",
        extra_args=["--workspace", "~/work/"],
        expected={"~/work/": {"flask": {"repo": _FLASK}}},
    ),
]


@pytest.mark.parametrize(
    list(DiscoverNestedFixture._fields),
    DISCOVER_NESTED_FIXTURES,
    ids=[fixture.test_id for fixture in DISCOVER_NESTED_FIXTURES],
)
def test_discover_recursive_uses_the_directory_of_each_checkout(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    test_id: str,
    config: str,
    extra_args: list[str],
    expected: dict[str, dict[str, object]],
) -> None:
    """``discover --recursive`` records where a checkout is, not where it scanned."""
    monkeypatch.setenv("HOME", str(tmp_path))
    init_git_repo(tmp_path / "code" / "python" / "flask", _FLASK)
    config_file = tmp_path / "repos.yaml"
    config_file.write_text(config, encoding="utf-8")

    cli(
        [
            "discover",
            "~/code",
            "--recursive",
            "--file",
            str(config_file),
            "--yes",
            *extra_args,
        ]
    )

    assert yaml.safe_load(config_file.read_text(encoding="utf-8")) == expected


def test_discover_detects_shallow_clone(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """Discover records ``git.depth: 1`` only for shallow checkouts."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    # A shallow clone is only meaningfully shallow when the remote carries more
    # history than --depth requests, so seed the remote with two commits. The
    # autouse ``setup`` fixture already injects ``git_commit_envvars`` into the
    # environment, so the subprocess inherits a valid commit identity.
    remote = tmp_path / "remote"
    subprocess.run(["git", "init", "-q", str(remote)], check=True)
    for message in ("first", "second"):
        subprocess.run(
            ["git", "-C", str(remote), "commit", "-q", "--allow-empty", "-m", message],
            check=True,
        )
    remote_url = f"file://{remote}"

    scan_dir = tmp_path / "code"
    scan_dir.mkdir()
    subprocess.run(
        ["git", "clone", "-q", remote_url, str(scan_dir / "fullrepo")],
        check=True,
    )
    subprocess.run(
        [
            "git",
            "clone",
            "-q",
            # --no-local forces the standard transport so --depth is honored
            # even when the source is on the same filesystem.
            "--no-local",
            "--depth",
            "1",
            remote_url,
            str(scan_dir / "shallowrepo"),
        ],
        check=True,
    )

    config_file = tmp_path / ".vcspull.yaml"
    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=str(config_file),
        recursive=False,
        workspace_root_override=None,
        yes=True,
        dry_run=False,
    )

    import yaml

    config = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    entries = {
        name: entry
        for repos in config.values()
        if isinstance(repos, dict)
        for name, entry in repos.items()
        if isinstance(entry, dict)
    }
    assert "git" not in entries["fullrepo"]
    assert entries["shallowrepo"]["git"]["depth"] == 1


def test_discover_detects_numeric_depth(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """Discover records ``git.depth: N`` for a depth>1 checkout."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    remote = tmp_path / "remote"
    subprocess.run(["git", "init", "-q", str(remote)], check=True)
    for message in ("first", "second", "third", "fourth"):
        subprocess.run(
            ["git", "-C", str(remote), "commit", "-q", "--allow-empty", "-m", message],
            check=True,
        )
    remote_url = f"file://{remote}"

    scan_dir = tmp_path / "code"
    scan_dir.mkdir()
    subprocess.run(
        [
            "git",
            "clone",
            "-q",
            # --no-local forces the standard transport so --depth is honored
            # even when the source is on the same filesystem.
            "--no-local",
            "--depth",
            "3",
            remote_url,
            str(scan_dir / "windowrepo"),
        ],
        check=True,
    )

    config_file = tmp_path / ".vcspull.yaml"
    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=str(config_file),
        recursive=False,
        workspace_root_override=None,
        yes=True,
        dry_run=False,
    )

    import yaml

    config = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    entries = {
        name: entry
        for repos in config.values()
        if isinstance(repos, dict)
        for name, entry in repos.items()
        if isinstance(entry, dict)
    }
    assert entries["windowrepo"]["git"]["depth"] == 3


@pytest.mark.parametrize(
    list(ConfigScopeFixture._fields),
    CONFIG_SCOPE_FIXTURES,
    ids=[fixture.test_id for fixture in CONFIG_SCOPE_FIXTURES],
)
def test_classify_scope(
    test_id: str,
    config_template: str,
    cwd_template: str,
    env: dict[str, str],
    expected_scope: ConfigScope,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """Ensure _classify_config_scope handles user/system/project/external paths."""
    base_home = tmp_path / "home"
    base_home.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    xdg_home = tmp_path / "xdg-home"
    (xdg_home / "vcspull").mkdir(parents=True)
    xdg_system = tmp_path / "xdg-system"
    (xdg_system / "vcspull").mkdir(parents=True)
    external = tmp_path / "external"
    (external / "configs").mkdir(parents=True)

    replacements = {
        "home": base_home,
        "project": project,
        "xdg_home": xdg_home,
        "xdg_system": xdg_system,
        "external": external,
    }

    def _expand(template: str) -> pathlib.Path:
        expanded = template
        for key, path in replacements.items():
            expanded = expanded.replace(f"{{{key}}}", str(path))
        return pathlib.Path(expanded)

    config_path = _expand(config_template)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.touch()

    cwd_path = _expand(cwd_template)
    cwd_path.mkdir(parents=True, exist_ok=True)

    monkeypatch.chdir(cwd_path)
    monkeypatch.setenv("HOME", str(base_home))
    for var in ["XDG_CONFIG_HOME", "XDG_CONFIG_DIRS"]:
        monkeypatch.delenv(var, raising=False)
    for key, value in env.items():
        expanded_value = value
        for name, path in replacements.items():
            expanded_value = expanded_value.replace(f"{{{name}}}", str(path))
        monkeypatch.setenv(key, expanded_value)

    scope = classify_scope(config_path, cwd=cwd_path, home=base_home)
    assert scope == expected_scope


@pytest.mark.parametrize(
    list(DiscoverLoadEdgeFixture._fields),
    DISCOVER_LOAD_EDGE_FIXTURES,
    ids=[fixture.test_id for fixture in DISCOVER_LOAD_EDGE_FIXTURES],
)
def test_discover_config_load_edges(
    test_id: str,
    mode: t.Literal["multi_home", "non_dict", "exception"],
    expected_log_fragment: str,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ensure discover handles configuration loading edge cases gracefully."""
    import logging

    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    scan_dir = tmp_path / "scan"
    scan_dir.mkdir(parents=True, exist_ok=True)

    if mode == "multi_home":
        fake_paths = [tmp_path / "a.yaml", tmp_path / "b.yaml"]
        monkeypatch.setattr(
            "vcspull.cli.discover.find_home_config_files",
            lambda filetype=None: fake_paths,
        )
        discover_repos(
            scan_dir_str=str(scan_dir),
            config_file_path_str=None,
            recursive=False,
            workspace_root_override=None,
            yes=True,
            dry_run=False,
        )
    else:
        config_file = tmp_path / "config.yaml"
        config_file.write_text("[]\n", encoding="utf-8")

        if mode == "non_dict":
            monkeypatch.setattr(
                "vcspull.cli.discover.DuplicateAwareConfigReader.load_with_duplicates",
                lambda _path: (["invalid"], {}, []),
            )
        else:  # mode == "exception"

            def _raise(_path: pathlib.Path) -> t.NoReturn:
                error_message = "ConfigReader failed"
                raise ValueError(error_message)

            monkeypatch.setattr(
                "vcspull.cli.discover.DuplicateAwareConfigReader.load_with_duplicates",
                _raise,
            )

        discover_repos(
            scan_dir_str=str(scan_dir),
            config_file_path_str=str(config_file),
            recursive=False,
            workspace_root_override=None,
            yes=True,
            dry_run=False,
        )

    assert expected_log_fragment in caplog.text


def test_discover_skips_repos_without_remote(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that discover skips git repos without a remote."""
    import logging

    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    scan_dir = tmp_path / "code"
    scan_dir.mkdir()

    # Create a repo without remote
    repo_path = scan_dir / "no-remote"
    repo_path.mkdir()
    subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True)

    config_file = tmp_path / ".vcspull.yaml"

    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=str(config_file),
        recursive=False,
        workspace_root_override=None,
        yes=True,
        dry_run=False,
    )

    # Should log a warning
    assert "Could not determine remote URL" in caplog.text


def test_discover_shows_existing_repos(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test that discover shows which repos already exist in config."""
    import logging

    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    scan_dir = tmp_path / "code"
    scan_dir.mkdir()

    # Create a git repo
    repo_path = scan_dir / "existing-repo"
    init_git_repo(repo_path, "git+https://github.com/user/existing-repo.git")

    config_file = tmp_path / ".vcspull.yaml"

    # First discovery
    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=str(config_file),
        recursive=False,
        workspace_root_override=None,
        yes=True,
        dry_run=False,
    )

    # Clear logs
    caplog.clear()

    # Second discovery (should find existing repo)
    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=str(config_file),
        recursive=False,
        workspace_root_override=None,
        yes=True,
        dry_run=False,
    )

    # Should mention existing repos
    assert "existing" in caplog.text.lower() or "already" in caplog.text.lower()


def test_discover_with_workspace_override(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """Test discover with workspace root override."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    scan_dir = tmp_path / "code"
    scan_dir.mkdir()

    # Create a git repo
    repo_path = scan_dir / "myrepo"
    init_git_repo(repo_path, "git+https://github.com/user/myrepo.git")

    config_file = tmp_path / ".vcspull.yaml"

    # Discover with workspace override
    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=str(config_file),
        recursive=False,
        workspace_root_override="~/projects/",
        yes=True,
        dry_run=False,
    )

    import yaml

    with config_file.open() as f:
        config = yaml.safe_load(f)

    # Should use the overridden workspace root
    assert "~/projects/" in config
    assert "myrepo" in config["~/projects/"]


@pytest.mark.parametrize(
    list(DiscoverExistingSummaryFixture._fields),
    DISCOVER_EXISTING_SUMMARY_FIXTURES,
    ids=[fixture.test_id for fixture in DISCOVER_EXISTING_SUMMARY_FIXTURES],
)
def test_discover_existing_summary_branches(
    test_id: str,
    repo_count: int,
    expected_log_fragment: str,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ensure existing repository summaries cover both detailed and aggregate forms."""
    import logging

    import yaml

    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    scan_dir = tmp_path / "code"
    scan_dir.mkdir()

    repos_config: dict[str, dict[str, dict[str, str]]] = {"~/code/": {}}
    for idx in range(repo_count):
        repo_name = f"repo-{idx}"
        repo_path = scan_dir / repo_name
        init_git_repo(repo_path, f"git+https://example.com/{repo_name}.git")
        repos_config["~/code/"][repo_name] = {
            "repo": f"git+https://example.com/{repo_name}.git",
        }

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(yaml.dump(repos_config), encoding="utf-8")

    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=str(config_file),
        recursive=False,
        workspace_root_override=None,
        yes=True,
        dry_run=True,
    )

    assert expected_log_fragment in caplog.text


@pytest.mark.parametrize(
    list(DiscoverNormalizationFixture._fields),
    DISCOVER_NORMALIZATION_FIXTURES,
    ids=[fixture.test_id for fixture in DISCOVER_NORMALIZATION_FIXTURES],
)
def test_discover_normalization_only_save(
    test_id: str,
    preexisting_config: dict[str, dict[str, dict[str, str]]],
    expected_workspace_label: str,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Normalization-only changes should still trigger a save."""
    import logging

    import yaml

    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    scan_dir = tmp_path / "code"
    scan_dir.mkdir()

    repo_path = scan_dir / "existing-repo"
    init_git_repo(repo_path, "git+https://example.com/existing.git")

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(yaml.dump(preexisting_config), encoding="utf-8")

    save_calls: list[tuple[pathlib.Path, dict[str, object]]] = []

    def _fake_save(path: pathlib.Path, data: dict[str, object]) -> None:
        save_calls.append((path, data))

    monkeypatch.setattr("vcspull.cli.discover.save_config", _fake_save)

    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=str(config_file),
        recursive=False,
        workspace_root_override=None,
        yes=True,
        dry_run=False,
    )

    assert save_calls, "Expected normalization changes to trigger a save."
    saved_path, saved_config = save_calls[-1]
    assert saved_path == config_file
    assert expected_workspace_label in saved_config
    assert "Successfully updated" in caplog.text


def test_discover_logs_redact_scan_and_repo_paths(
    user_path: pathlib.Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: MonkeyPatch,
) -> None:
    """Warnings and info logs should display PrivatePath-collapsed values."""
    scan_dir = user_path / "projects"
    repo_dir = scan_dir / "demo"
    (repo_dir / ".git").mkdir(parents=True, exist_ok=True)

    caplog.set_level(logging.INFO, logger="vcspull.cli.discover")

    monkeypatch.setattr(
        "vcspull.cli.discover.get_git_origin_url",
        lambda _path: None,
    )

    config_file = user_path / ".vcspull.yaml"
    config_file.write_text("{}\n", encoding="utf-8")

    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=str(config_file),
        recursive=False,
        workspace_root_override=None,
        yes=True,
        dry_run=True,
    )

    repo_display = str(PrivatePath(repo_dir))
    scan_display = str(PrivatePath(scan_dir))
    assert repo_display in caplog.text
    assert scan_display in caplog.text


def test_discover_user_config_prefers_absolute_workspace_label(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """User-level configs default to tilde-prefixed workspace labels."""
    import logging

    import yaml

    caplog.set_level(logging.INFO)

    home = tmp_path
    monkeypatch.setenv("HOME", str(home))

    scan_dir = home / "study" / "golang"
    scan_dir.mkdir(parents=True)
    monkeypatch.chdir(scan_dir)

    init_git_repo(scan_dir / "moby", "git+https://github.com/moby/moby.git")
    init_git_repo(
        scan_dir / "typescript-go",
        "git+https://github.com/microsoft/typescript-go.git",
    )

    config_file = home / ".vcspull.yaml"
    config_file.write_text(
        yaml.dump(
            {
                "~/study/ai-agents/": {
                    "aider": {
                        "repo": "git@github.com:Aider-AI/aider.git",
                    },
                },
            },
        ),
        encoding="utf-8",
    )

    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=None,
        recursive=False,
        workspace_root_override=None,
        yes=True,
        dry_run=False,
    )

    assert "Successfully updated ~/.vcspull.yaml" in caplog.text

    with config_file.open(encoding="utf-8") as fh:
        config_data = yaml.safe_load(fh)

    assert config_data is not None
    assert "~/study/golang/" in config_data
    assert "./" not in config_data
    assert set(config_data["~/study/golang/"]) == {"moby", "typescript-go"}


def test_discover_project_config_retains_relative_workspace_label(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
) -> None:
    """Project-level configs keep relative './' workspace sections."""
    import yaml

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    project_root = tmp_path / "project"
    project_root.mkdir()
    monkeypatch.chdir(project_root)

    init_git_repo(project_root / "repo-a", "git+https://github.com/example/repo-a.git")
    init_git_repo(project_root / "repo-b", "git+https://github.com/example/repo-b.git")

    config_file = project_root / ".vcspull.yaml"
    config_file.write_text(
        yaml.dump({}),
        encoding="utf-8",
    )

    discover_repos(
        scan_dir_str=str(project_root),
        config_file_path_str=str(config_file),
        recursive=False,
        workspace_root_override=None,
        yes=True,
        dry_run=False,
    )

    with config_file.open(encoding="utf-8") as fh:
        config_data = yaml.safe_load(fh)

    assert config_data is not None
    assert "./" in config_data
    assert set(config_data["./"]) == {"repo-a", "repo-b"}


@pytest.mark.parametrize(
    list(DiscoverInvalidWorkspaceFixture._fields),
    DISCOVER_INVALID_WORKSPACE_FIXTURES,
    ids=[fixture.test_id for fixture in DISCOVER_INVALID_WORKSPACE_FIXTURES],
)
def test_discover_skips_non_dict_workspace(
    test_id: str,
    workspace_section: list[str],
    expected_warning: str,
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Repos targeting non-dict workspaces should be skipped without saving."""
    import logging

    import yaml

    caplog.set_level(logging.INFO)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    scan_dir = tmp_path / "code"
    scan_dir.mkdir()

    repo_path = scan_dir / "new-repo"
    init_git_repo(repo_path, "git+https://example.com/new.git")

    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(
        yaml.dump({"~/code/": workspace_section}),
        encoding="utf-8",
    )

    def _fail_save(path: pathlib.Path, data: dict[str, object]) -> None:
        error_message = "save_config should not be called when skipping repo"
        raise AssertionError(error_message)

    monkeypatch.setattr("vcspull.cli.discover.save_config", _fail_save)

    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=str(config_file),
        recursive=False,
        workspace_root_override=None,
        yes=True,
        dry_run=False,
    )

    assert expected_warning in caplog.text


# ---------------------------------------------------------------------------
# DiscoverAction classifier unit tests
# ---------------------------------------------------------------------------

from vcspull.cli.discover import DiscoverAction, _classify_discover_action  # noqa: E402

_DISC_SSH = "git+git@github.com:testuser/repo1.git"


class DiscoverActionFixture(t.NamedTuple):
    """Fixture for _classify_discover_action unit tests."""

    test_id: str
    existing_entry: dict[str, t.Any] | str | None
    expected_action: DiscoverAction


DISCOVER_ACTION_FIXTURES: list[DiscoverActionFixture] = [
    DiscoverActionFixture("add-new", None, DiscoverAction.ADD),
    DiscoverActionFixture(
        "skip-existing", {"repo": _DISC_SSH}, DiscoverAction.SKIP_EXISTING
    ),
    DiscoverActionFixture(
        "skip-pinned-global",
        {"repo": _DISC_SSH, "options": {"pin": True}},
        DiscoverAction.SKIP_PINNED,
    ),
    DiscoverActionFixture(
        "skip-pinned-discover-specific",
        {"repo": _DISC_SSH, "options": {"pin": {"discover": True}}},
        DiscoverAction.SKIP_PINNED,
    ),
    DiscoverActionFixture(
        "not-pinned-import-only",
        {"repo": _DISC_SSH, "options": {"pin": {"import": True}}},
        DiscoverAction.SKIP_EXISTING,
    ),
    DiscoverActionFixture("str-entry", _DISC_SSH, DiscoverAction.SKIP_EXISTING),
]


@pytest.mark.parametrize(
    list(DiscoverActionFixture._fields),
    DISCOVER_ACTION_FIXTURES,
    ids=[f.test_id for f in DISCOVER_ACTION_FIXTURES],
)
def test_classify_discover_action(
    test_id: str,
    existing_entry: dict[str, t.Any] | str | None,
    expected_action: DiscoverAction,
) -> None:
    """Test _classify_discover_action covers all permutations."""
    action = _classify_discover_action(existing_entry)
    assert action == expected_action


def test_discover_shared_handle_refusal_project_warning_and_aliased_checkout(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``discover`` skips shared handles, warns on project, and skips aliased repos."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("VCSPULL_NO_PROJECT", raising=False)

    scan = tmp_path / "scan"
    init_git_repo(scan / "taken-handle", "git+https://example.com/taken.git")
    init_git_repo(scan / "proj-handle", "git+https://example.com/proj.git")
    init_git_repo(scan / "docs", "git+https://example.com/docs.git")
    init_git_repo(scan / "scoped-docs", "git+https://example.com/scoped-docs.git")

    config_dir = tmp_path / ".config" / "vcspull"
    config_dir.mkdir(parents=True)
    save_config_yaml(
        config_dir / "user.yaml",
        {
            "~/other/": {
                "manual": {
                    "repo": "git+https://example.com/manual.git",
                    "alias": "taken-handle",
                },
            },
            "~/scan/": {
                "scoped-docs": {
                    "repo": "git+https://example.com/scoped-docs.git",
                    "alias": "scoped-alias",
                },
            },
        },
    )

    project = tmp_path / "proj"
    project.mkdir()
    save_config_yaml(
        project / ".vcspull.yaml",
        {
            "./": {
                "inside": {
                    "repo": "git+https://example.com/inside.git",
                    "alias": "proj-handle",
                },
            },
        },
    )
    monkeypatch.chdir(project)

    target = tmp_path / ".vcspull.yaml"
    save_config_yaml(
        target,
        {
            "~/custom/": {
                "aliased_key": {
                    "repo": "git+https://example.com/docs.git",
                    "path": str(scan / "docs"),
                    "alias": "libtmux-docs",
                },
            },
        },
    )

    with caplog.at_level(logging.WARNING, logger="vcspull.cli.discover"):
        discover_repos(
            scan_dir_str=str(scan),
            config_file_path_str=None,
            recursive=False,
            workspace_root_override=None,
            yes=True,
            dry_run=False,
        )

    written = yaml.safe_load(target.read_text(encoding="utf-8"))
    scan_section = written.get("~/scan/", {})
    assert "taken-handle" not in scan_section
    assert "docs" not in scan_section
    assert "scoped-docs" not in scan_section
    assert scan_section["proj-handle"] == {"repo": "git+https://example.com/proj.git"}
    assert "alias" not in scan_section["proj-handle"]
    assert written["~/custom/"]["aliased_key"]["alias"] == "libtmux-docs"
    warning_messages = [r.getMessage() for r in caplog.records]
    assert any(
        "Skipping 'taken-handle': name 'taken-handle' equals the alias" in msg
        for msg in warning_messages
    )
    assert any(
        "Adding 'proj-handle': name 'proj-handle' equals the alias" in msg
        for msg in warning_messages
    )


def test_discover_caps_large_preview(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Discover caps >10 preview and import logs."""
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    scan_dir = tmp_path / "many"
    scan_dir.mkdir()
    for idx in range(13):
        init_git_repo(
            scan_dir / f"repo-{idx:02d}",
            f"git+https://example.com/repo-{idx:02d}.git",
        )

    write_config(tmp_path / ".vcspull.yaml", "{}\n")
    # discover writes all 13 and caps logs at 10
    discover_repos(
        scan_dir_str=str(scan_dir),
        config_file_path_str=None,
        recursive=False,
        workspace_root_override=None,
        yes=True,
        dry_run=False,
    )
    plain = re.sub(
        r"\x1b\[[0-9;]*m",
        "",
        "\n".join(record.getMessage() for record in caplog.records),
    )
    assert plain.count("and 3 more repositories") == 2


def test_discover_respects_no_color_and_non_tty_stdin(
    tmp_path: pathlib.Path,
    monkeypatch: MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Suppress ANSI under ``NO_COLOR`` and refuse non-TTY ``discover`` prompts."""
    import logging

    from vcspull.cli import cli

    caplog.set_level(logging.INFO)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    scan_dir = tmp_path / "code"
    scan_dir.mkdir()
    init_git_repo(scan_dir / "demo-repo", "https://github.com/example/demo-repo.git")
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

    cli(["discover", str(scan_dir), "--file", str(config_file)])

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "\x1b[" not in logged
    assert len(prompts) == 1
    assert "\x1b[" not in prompts[0]
    assert not config_file.exists()

    # --color never also suppresses ANSI when NO_COLOR is unset on a TTY.
    monkeypatch.delenv("NO_COLOR", raising=False)
    caplog.clear()
    prompts.clear()
    cli(["discover", str(scan_dir), "--file", str(config_file), "--color", "never"])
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
        cli(["discover", str(scan_dir), "--file", str(config_file)])

    assert excinfo.value.code == 1
    non_tty_logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "Non-interactive mode" in non_tty_logged
    assert "\x1b[" not in non_tty_logged
    assert not config_file.exists()
