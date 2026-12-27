"""Tests for vcspull fmt command."""

from __future__ import annotations

import contextlib
import json
import logging
import pathlib
import typing as t

import pytest
import yaml

from tests.helpers import write_config
from vcspull._internal.config_reader import DuplicateAwareConfigReader
from vcspull._internal.private_path import PrivatePath
from vcspull.cli import cli
from vcspull.cli.fmt import format_config, format_config_file, normalize_repo_config
from vcspull.config import (
    canonicalize_workspace_path,
    normalize_workspace_roots,
    save_config_yaml,
    workspace_root_label,
)
from vcspull.types import ConfigStyle, RawRepoEntry, RepoEntryDict

if t.TYPE_CHECKING:
    from _pytest.logging import LogCaptureFixture
    from libvcs.pytest_plugin import CreateRepoFn
    from syrupy.assertion import SnapshotAssertion


class WorkspaceRootFixture(t.NamedTuple):
    """Fixture for workspace root normalization cases."""

    test_id: str
    config_factory: t.Callable[[pathlib.Path], dict[str, object]]


WORKSPACE_ROOT_FIXTURES: list[WorkspaceRootFixture] = [
    WorkspaceRootFixture(
        test_id="tilde-mixed-trailing-slash",
        config_factory=lambda _base: {
            "~/study/c": {
                "cpython": {"repo": "git+https://github.com/python/cpython.git"},
            },
            "~/study/c/": {
                "tmux": {"repo": "git+https://github.com/tmux/tmux.git"},
            },
        },
    ),
    WorkspaceRootFixture(
        test_id="home-vs-absolute",
        config_factory=lambda base: {
            str(base / "study" / "c"): {
                "cpython": {"repo": "git+https://github.com/python/cpython.git"},
            },
            "~/study/c/": {
                "tmux": {"repo": "git+https://github.com/tmux/tmux.git"},
            },
        },
    ),
    WorkspaceRootFixture(
        test_id="relative-vs-tilde",
        config_factory=lambda _base: {
            "./study/c": {
                "cpython": {"repo": "git+https://github.com/python/cpython.git"},
            },
            "~/study/c/": {
                "tmux": {"repo": "git+https://github.com/tmux/tmux.git"},
            },
        },
    ),
]


@pytest.mark.parametrize(
    list(WorkspaceRootFixture._fields),
    [
        (
            fixture.test_id,
            fixture.config_factory,
        )
        for fixture in WORKSPACE_ROOT_FIXTURES
    ],
    ids=[fixture.test_id for fixture in WORKSPACE_ROOT_FIXTURES],
)
def test_workspace_root_normalization(
    test_id: str,
    config_factory: t.Callable[[pathlib.Path], dict[str, object]],
    snapshot_json: SnapshotAssertion,
) -> None:
    """Ensure format_config merges duplicate workspace roots."""
    home_dir = pathlib.Path.home()
    config = config_factory(home_dir)

    canonical_paths = {
        canonicalize_workspace_path(label, cwd=home_dir) for label in config
    }
    expected_labels = [
        workspace_root_label(path, cwd=home_dir, home=home_dir)
        for path in sorted(canonical_paths, key=lambda p: p.as_posix())
    ]

    normalized_config, _map, conflicts, merge_changes = normalize_workspace_roots(
        config,
        cwd=home_dir,
        home=home_dir,
    )
    assert conflicts == []
    assert sorted(normalized_config.keys()) == expected_labels
    formatted, _changes = format_config(normalized_config)
    assert sorted(formatted.keys()) == expected_labels
    assert formatted == snapshot_json
    assert merge_changes >= len(config) - len(canonical_paths)


def test_normalize_repo_config_compact_to_verbose() -> None:
    """Compact repository config should expand to verbose form."""
    compact = "git+https://github.com/user/repo.git"
    normalized = normalize_repo_config(compact)
    assert normalized == {"repo": compact}


def test_normalize_repo_config_url_to_repo() -> None:
    """Entries using url key should be converted to repo."""
    config_with_url = {"url": "git+https://github.com/user/repo.git"}
    normalized = normalize_repo_config(config_with_url)
    assert normalized == {"repo": "git+https://github.com/user/repo.git"}


def test_normalize_repo_config_already_verbose() -> None:
    """Verbose configs should remain unchanged."""
    config = {"repo": "git+https://github.com/user/repo.git"}
    normalized = normalize_repo_config(config)
    assert normalized == config


def test_normalize_repo_config_preserves_extras() -> None:
    """Extra fields should be preserved during normalization."""
    config = {
        "url": "git+https://github.com/user/repo.git",
        "remotes": {"upstream": "git+https://github.com/upstream/repo.git"},
        "shell_command_after": "ln -sf /foo /bar",
    }
    normalized = normalize_repo_config(config)
    assert normalized == {
        "repo": "git+https://github.com/user/repo.git",
        "remotes": {"upstream": "git+https://github.com/upstream/repo.git"},
        "shell_command_after": "ln -sf /foo /bar",
    }


def test_normalize_repo_config_migrates_options() -> None:
    """Formatting emits canonical fields without mutating the input."""
    entry = {
        "repo": "git+https://example.com/repo.git",
        "options": {"rev": "main", "shallow": True, "pin": {"import": True}},
    }
    normalized = normalize_repo_config(entry)
    assert normalized == {
        "repo": entry["repo"],
        "working_copy": {"rev": "main"},
        "git": {"depth": 1},
        "pin": {"import": True},
    }
    assert "options" in entry
    assert normalize_repo_config(normalized) == normalized


def test_normalize_repo_config_both_url_and_repo() -> None:
    """When url and repo keys coexist, keep config unchanged."""
    config = {
        "url": "git+https://github.com/user/repo1.git",
        "repo": "git+https://github.com/user/repo2.git",
    }
    normalized = normalize_repo_config(config)
    assert normalized == config


def test_format_config_sorts_directories(snapshot_json: SnapshotAssertion) -> None:
    """Workspace roots should be sorted alphabetically."""
    config = {
        "~/zzz/": {"repo1": "url1"},
        "~/aaa/": {"repo2": "url2"},
        "~/mmm/": {"repo3": "url3"},
    }
    formatted, changes = format_config(config)
    assert formatted == snapshot_json
    assert changes > 0


def test_format_config_sorts_repositories(snapshot_json: SnapshotAssertion) -> None:
    """Repositories within a workspace root should be sorted."""
    config = {
        "~/projects/": {
            "zebra": "url1",
            "alpha": "url2",
            "beta": "url3",
        },
    }
    formatted, changes = format_config(config)
    assert formatted == snapshot_json
    assert changes > 0


def test_format_config_converts_compact_entries(
    snapshot_json: SnapshotAssertion,
) -> None:
    """Compact repository entries should convert to verbose form."""
    config = {
        "~/projects/": {
            "repo1": "git+https://github.com/user/repo1.git",
            "repo2": {"url": "git+https://github.com/user/repo2.git"},
            "repo3": {"repo": "git+https://github.com/user/repo3.git"},
        },
    }
    formatted, changes = format_config(config)
    assert formatted == snapshot_json
    assert changes == 2


def test_format_config_no_changes_when_already_normalized(
    snapshot_json: SnapshotAssertion,
) -> None:
    """Formatter should report zero changes for already-normalized configs."""
    config = {
        "~/aaa/": {
            "alpha": {"repo": "url1"},
            "beta": {"repo": "url2"},
        },
        "~/bbb/": {
            "charlie": {"repo": "url3"},
        },
    }
    formatted, changes = format_config(config)
    assert formatted == snapshot_json
    assert changes == 0


def test_format_config_complex_changes(snapshot_json: SnapshotAssertion) -> None:
    """Formatter should handle sorting and conversions together."""
    config = {
        "~/zzz/": {
            "zebra": "compact-url",
            "alpha": {"url": "verbose-url"},
            "beta": {
                "repo": "already-good",
                "remotes": {"upstream": "upstream-url"},
            },
        },
        "~/aaa/": {
            "repo1": "another-compact",
        },
    }
    formatted, changes = format_config(config)
    assert formatted == snapshot_json
    assert changes > 0


def test_format_config_file_without_write(
    tmp_path: pathlib.Path,
    caplog: LogCaptureFixture,
) -> None:
    """format_config_file should log issues without modifying when write=False."""
    config_file = tmp_path / ".vcspull.yaml"
    original_config = {
        "~/zzz/": {
            "repo2": "url2",
            "repo1": {"url": "url1"},
        },
        "~/aaa/": {
            "repo3": "url3",
        },
    }

    config_file.write_text(yaml.dump(original_config), encoding="utf-8")

    with caplog.at_level(logging.INFO):
        format_config_file(str(config_file), write=False, format_all=False)

    saved_config = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert saved_config == original_config
    assert "formatting issue" in caplog.text
    assert "Run with --write to apply" in caplog.text


def test_format_config_file_with_write(
    tmp_path: pathlib.Path,
    snapshot_yaml: SnapshotAssertion,
) -> None:
    """format_config_file should rewrite file when write=True."""
    config_file = tmp_path / ".vcspull.yaml"
    original_config = {
        "~/zzz/": {
            "repo2": "url2",
            "repo1": {"url": "url1"},
        },
    }
    config_file.write_text(yaml.dump(original_config), encoding="utf-8")

    format_config_file(str(config_file), write=True, format_all=False)

    yaml_text = config_file.read_text(encoding="utf-8")
    assert yaml_text == snapshot_yaml


def test_format_config_file_invalid_yaml(
    tmp_path: pathlib.Path,
    caplog: LogCaptureFixture,
) -> None:
    """Invalid YAML should be reported without crashing."""
    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text("invalid: yaml: content:", encoding="utf-8")

    with caplog.at_level(logging.ERROR):
        format_config_file(str(config_file), write=False, format_all=False)

    assert f"{PrivatePath(config_file)}: invalid YAML at line 1" in caplog.text


def test_format_config_file_missing_config(
    tmp_path: pathlib.Path,
    caplog: LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Formatting without available config should emit an error."""
    monkeypatch.chdir(tmp_path)

    home_config = pathlib.Path("~/.vcspull.yaml").expanduser()
    if home_config.exists():
        home_config.unlink()

    with caplog.at_level(logging.ERROR):
        format_config_file(None, write=False, format_all=False)

    assert "No configuration file found" in caplog.text


def test_format_config_file_reports_changes(
    tmp_path: pathlib.Path,
    caplog: LogCaptureFixture,
) -> None:
    """Detailed change summary should be logged for pending updates."""
    config_file = tmp_path / ".vcspull.yaml"
    yaml_content = """~/zzz/:
  compact1: url1
  compact2: url2
  verbose1:
    url: url3
  verbose2:
    url: url4
    pin: {fmt: true}
  tagged1: {repo: url6, rev: v1}
  tagged2: {repo: url6, rev: v1, pin: {fmt: true}}
~/aaa/:
  repo: url5
"""
    config_file.write_text(yaml_content, encoding="utf-8")

    with caplog.at_level(logging.INFO):
        format_config_file(str(config_file), write=False, format_all=False)

    text = caplog.text
    assert "compact to verbose format" in text
    assert "1 repository from 'url' to 'repo' key" in text
    assert "Options of 1 repository move to 'working_copy'" in text
    assert "Directories will be sorted alphabetically" in text
    assert "Run with --write to apply" in text


def test_format_config_file_uses_private_path_in_logs(
    user_path: pathlib.Path,
    caplog: LogCaptureFixture,
) -> None:
    """CLI logs should redact the home directory via PrivatePath."""
    config_file = user_path / ".vcspull.yaml"
    config_file.write_text(
        """~/projects/:
  zebra: url1
  alpha: url2
""",
        encoding="utf-8",
    )

    with caplog.at_level(logging.INFO):
        format_config_file(str(config_file), write=True, format_all=False)

    expected_path = str(PrivatePath(config_file))
    text = caplog.text
    assert f"in {expected_path}" in text
    assert f"Successfully formatted {expected_path}" in text


def test_format_all_configs(
    tmp_path: pathlib.Path,
    caplog: LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """format_config_file with --all should process discovered configs."""
    home = tmp_path / "home"
    config_dir = home / ".config" / "vcspull"
    config_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))

    home_config = home / ".vcspull.yaml"
    home_config.write_text(
        yaml.dump({"~/projects/": {"repo1": {"repo": "url1"}}}),
        encoding="utf-8",
    )

    work_config = config_dir / "work.yaml"
    work_config.write_text(
        """~/work/:
  repo2: url2
  repo1: url1
""",
        encoding="utf-8",
    )

    local_root = tmp_path / "project"
    local_root.mkdir()
    local_config = local_root / ".vcspull.yaml"
    local_config.write_text(
        yaml.dump({"./": {"repo3": {"url": "url3"}}}),
        encoding="utf-8",
    )

    monkeypatch.chdir(local_root)

    with caplog.at_level(logging.INFO):
        format_config_file(None, write=False, format_all=True)

    text = caplog.text
    assert "Found 3 configuration files to format" in text
    assert str(PrivatePath(home_config)) in text
    assert str(PrivatePath(work_config)) in text
    assert str(PrivatePath(local_config)) in text
    assert "already formatted correctly" in text
    assert "Repositories in ~/work/ will be sorted alphabetically" in text
    assert "All 3 configuration files processed successfully" in text


def test_format_config_detects_and_merges_duplicate_roots(
    tmp_path: pathlib.Path,
    caplog: LogCaptureFixture,
) -> None:
    """Duplicate workspace roots should be detected and merged by default."""
    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(
        """~/study/c/:
  repo1: url1
~/study/c/:
  repo2: url2
""",
        encoding="utf-8",
    )

    with caplog.at_level(logging.INFO):
        format_config_file(str(config_file), write=False, format_all=False)

    text = caplog.text
    assert "Merged" in text
    assert "workspace root" in text


def test_format_config_no_merge_flag_skips_duplicate_merge(
    tmp_path: pathlib.Path,
    caplog: LogCaptureFixture,
    snapshot_yaml: SnapshotAssertion,
) -> None:
    """--no-merge should prevent duplicate workspace roots from being combined."""
    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(
        """~/study/c/:
  repo1: url1
~/study/c/:
  repo2: url2
""",
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        format_config_file(
            str(config_file),
            write=True,
            format_all=False,
            merge_roots=False,
        )

    text = caplog.text
    assert "skipping merge" in text
    yaml_text = config_file.read_text(encoding="utf-8")
    assert yaml_text == snapshot_yaml


def test_fmt_no_merge_keeps_every_repeated_section(tmp_path: pathlib.Path) -> None:
    """``fmt --write --no-merge`` formats repeated sections without dropping any."""
    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(
        """~/study/c/:
  zlib: url-z
  bash: url-b
~/study/a/:
  awk: url-a
~/study/c/:
  zlib: url-other
  tmux: url-t
""",
        encoding="utf-8",
    )

    cli(["fmt", "--file", str(config_file), "--write", "--no-merge"])

    assert DuplicateAwareConfigReader.load_items(config_file) == [
        ("~/study/a/", {"awk": {"repo": "url-a"}}),
        ("~/study/c/", {"bash": {"repo": "url-b"}, "zlib": {"repo": "url-z"}}),
        ("~/study/c/", {"tmux": {"repo": "url-t"}, "zlib": {"repo": "url-other"}}),
    ]


def test_format_config_merges_duplicate_roots_when_writing(
    tmp_path: pathlib.Path,
    snapshot_yaml: SnapshotAssertion,
) -> None:
    """When merging, formatted file should contain combined repositories."""
    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(
        """~/study/c/:
  repo1: url1
~/study/c/:
  repo2: url2
""",
        encoding="utf-8",
    )

    format_config_file(str(config_file), write=True, format_all=False)

    yaml_text = config_file.read_text(encoding="utf-8")
    assert yaml_text == snapshot_yaml


@pytest.mark.parametrize("option", [[], ["--no-merge"]], ids=["merge", "no-merge"])
@pytest.mark.parametrize(
    ("first_root", "second_root", "second_if"),
    [
        ("~/code/", "~/code", ""),
        ("~/code/", "$HOME/code/", ""),
        ("~/code/", "~/code", ", if: {hostname: no-such-machine}"),
        ("~/code/", "~/code/", ""),
    ],
    ids=["slash", "variable", "other-machine", "same-spelling"],
)
def test_fmt_keeps_the_definition_in_use(
    first_root: str,
    second_root: str,
    second_if: str,
    option: list[str],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Joining or sorting roots never changes which repository is synced."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    write_config(
        tmp_path / ".vcspull.yaml",
        f"""\
{first_root}:
  flask: {{repo: git+https://example.com/first/flask.git}}
{second_root}:
  flask: {{repo: git+https://example.com/second/flask.git{second_if}}}
""",
    )

    def listed() -> list[tuple[str, str]]:
        capsys.readouterr()
        cli(["list", "--json"])
        return [
            (repo["name"], repo["url"]) for repo in json.loads(capsys.readouterr().out)
        ]

    before = listed()
    cli(["fmt", "--write", *option])
    assert listed() == before


class FmtIntegrationFixture(t.NamedTuple):
    """Fixture for parametrized fmt CLI integration tests."""

    test_id: str
    cli_args: list[str]
    expected_log_fragment: str


FMT_CLI_FIXTURES: list[FmtIntegrationFixture] = [
    FmtIntegrationFixture(
        test_id="merge-default",
        cli_args=["fmt", "-f", "{config}", "--write"],
        expected_log_fragment="Merged",
    ),
    FmtIntegrationFixture(
        test_id="no-merge",
        cli_args=["fmt", "-f", "{config}", "--write", "--no-merge"],
        expected_log_fragment="skipping merge",
    ),
]


@pytest.mark.parametrize(
    list(FmtIntegrationFixture._fields),
    FMT_CLI_FIXTURES,
    ids=[fixture.test_id for fixture in FMT_CLI_FIXTURES],
)
def test_fmt_cli_integration(
    tmp_path: pathlib.Path,
    caplog: LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_yaml: SnapshotAssertion,
    test_id: str,
    cli_args: list[str],
    expected_log_fragment: str,
) -> None:
    """Run vcspull fmt via CLI to ensure duplicate handling respects flags."""
    del test_id  # Used only for parametrize ID
    config_file = tmp_path / ".vcspull.yaml"
    config_file.write_text(
        """~/study/c/:
  repo1: url1
~/study/c/:
  repo2: url2
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    formatted_args = [
        arg.format(config=str(config_file)) if "{config}" in arg else arg
        for arg in cli_args
    ]

    with caplog.at_level(logging.INFO), contextlib.suppress(SystemExit):
        cli(formatted_args)

    yaml_text = config_file.read_text(encoding="utf-8")
    assert yaml_text == snapshot_yaml
    assert expected_log_fragment in caplog.text


# ---------------------------------------------------------------------------
# FmtAction classifier unit tests
# ---------------------------------------------------------------------------

from vcspull.cli.fmt import FmtAction, _classify_fmt_action  # noqa: E402

_FMT_SSH = "git+git@github.com:testuser/repo1.git"


class FmtActionFixture(t.NamedTuple):
    """Fixture for _classify_fmt_action unit tests."""

    test_id: str
    repo_data: dict[str, t.Any] | str
    expected_action: FmtAction


FMT_ACTION_FIXTURES: list[FmtActionFixture] = [
    FmtActionFixture("normalize-string", _FMT_SSH, FmtAction.NORMALIZE),
    FmtActionFixture("normalize-url-key", {"url": _FMT_SSH}, FmtAction.NORMALIZE),
    FmtActionFixture("no-change-normal-dict", {"repo": _FMT_SSH}, FmtAction.NO_CHANGE),
    FmtActionFixture(
        "skip-pinned-global",
        {"repo": _FMT_SSH, "options": {"pin": True}},
        FmtAction.SKIP_PINNED,
    ),
    FmtActionFixture(
        "skip-pinned-fmt-specific",
        {"repo": _FMT_SSH, "options": {"pin": {"fmt": True}}},
        FmtAction.SKIP_PINNED,
    ),
    FmtActionFixture(
        "not-pinned-import-only",
        {"url": _FMT_SSH, "options": {"pin": {"import": True}}},
        FmtAction.NORMALIZE,
    ),
    FmtActionFixture(
        "normalize-unrelated-options",
        {"repo": _FMT_SSH, "options": {"pin": {"import": True}}},
        FmtAction.NORMALIZE,
    ),
]


@pytest.mark.parametrize(
    list(FmtActionFixture._fields),
    FMT_ACTION_FIXTURES,
    ids=[f.test_id for f in FMT_ACTION_FIXTURES],
)
def test_classify_fmt_action(
    test_id: str,
    repo_data: dict[str, t.Any] | str,
    expected_action: FmtAction,
) -> None:
    """Test _classify_fmt_action covers all permutations."""
    action, _result = _classify_fmt_action(repo_data)
    assert action == expected_action


def test_fmt_rejects_invalid_options_before_writing(
    tmp_path: pathlib.Path, caplog: LogCaptureFixture
) -> None:
    """A failed migration leaves the entire config unchanged."""
    from vcspull.config import save_config_yaml

    config = tmp_path / "workspace.yaml"
    save_config_yaml(
        config, {"./": {"repo": {"repo": _FMT_SSH, "options": {"deph": 4}}}}
    )
    before = config.read_bytes()
    assert format_config_file(str(config), write=True) == 1
    with pytest.raises(SystemExit) as exc_info:
        cli(["fmt", "--file", str(config), "--write"])
    assert exc_info.value.code == 1
    assert config.read_bytes() == before
    assert any("options.deph" in record.getMessage() for record in caplog.records)


class FmtStyleFixture(t.NamedTuple):
    """Fixture for format_config style conversion."""

    test_id: str
    style: ConfigStyle
    expected_entry: RawRepoEntry


FMT_STYLE_FIXTURES: list[FmtStyleFixture] = [
    FmtStyleFixture(
        test_id="concise-collapses-to-string",
        style=ConfigStyle.CONCISE,
        expected_entry="git+https://github.com/pallets/flask.git",
    ),
    FmtStyleFixture(
        test_id="standard-uses-repo-dict",
        style=ConfigStyle.STANDARD,
        expected_entry={"repo": "git+https://github.com/pallets/flask.git"},
    ),
]


@pytest.mark.parametrize(
    list(FmtStyleFixture._fields),
    FMT_STYLE_FIXTURES,
    ids=[fixture.test_id for fixture in FMT_STYLE_FIXTURES],
)
def test_format_config_applies_style(
    test_id: str,
    style: ConfigStyle,
    expected_entry: RawRepoEntry,
) -> None:
    """format_config(style=...) restyles entries to the requested form."""
    del test_id
    config_data = {
        "~/code/": {"flask": {"repo": "git+https://github.com/pallets/flask.git"}},
    }

    formatted, changes = format_config(config_data, style=style)

    assert formatted == {"~/code/": {"flask": expected_entry}}
    if style is ConfigStyle.CONCISE:
        assert changes == 1
    else:
        assert changes == 0


def test_format_config_style_concise_idempotent() -> None:
    """Already-concise entries report zero changes under ConfigStyle.CONCISE."""
    config_data = {
        "~/code/": {"flask": "git+https://github.com/pallets/flask.git"},
    }
    formatted, changes = format_config(config_data, style=ConfigStyle.CONCISE)
    assert formatted == config_data
    assert changes == 0


def test_format_config_style_migrates_legacy_and_respects_pin(
    caplog: LogCaptureFixture,
) -> None:
    """Style restyling composes with canonical v1.69 migration and entry-level pin."""
    config_data: dict[str, dict[str, RepoEntryDict]] = {
        "~/code/": {
            "legacy": {
                "repo": "git+https://github.com/pallets/flask.git",
                "options": {"rev": "main", "shallow": True},
            },
            "pinned": {
                "url": "git+https://github.com/django/django.git",
                "pin": {"fmt": True},
            },
        },
    }

    verbose_cfg, verbose_changes = format_config(config_data, style=ConfigStyle.VERBOSE)
    assert verbose_changes == 1
    verbose_section = verbose_cfg["~/code/"]
    assert isinstance(verbose_section, dict)
    assert verbose_section["legacy"] == {
        "repo": "git+https://github.com/pallets/flask.git",
        "vcs": "git",
        "remotes": {"origin": "https://github.com/pallets/flask.git"},
        "working_copy": {"rev": "main"},
        "git": {"depth": 1},
    }
    assert verbose_section["pinned"] == config_data["~/code/"]["pinned"]

    with caplog.at_level(logging.WARNING):
        concise_cfg, concise_changes = format_config(
            config_data, style=ConfigStyle.CONCISE
        )
    assert concise_changes == 1
    concise_section = concise_cfg["~/code/"]
    assert isinstance(concise_section, dict)
    assert concise_section["legacy"] == {
        "repo": "git+https://github.com/pallets/flask.git",
        "working_copy": {"rev": "main"},
        "git": {"depth": 1},
    }
    assert concise_section["pinned"] == config_data["~/code/"]["pinned"]
    assert any("'legacy' has extra keys" in r.getMessage() for r in caplog.records)
    assert not any("'pinned'" in r.getMessage() for r in caplog.records)


def test_fmt_cli_style_bidirectional_roundtrip(
    tmp_path: pathlib.Path,
    caplog: LogCaptureFixture,
) -> None:
    """CLI --style round-trips across styles without losing extra blocks."""
    from vcspull.config import save_config_yaml

    config_file = tmp_path / "repos.yaml"
    save_config_yaml(
        config_file,
        {
            "~/code/": {
                "plain": "git+https://github.com/pallets/flask.git",
                "configured": {
                    "repo": "git+https://github.com/django/django.git",
                    "working_copy": {"branch": "main", "sync": {"dirty": "preserve"}},
                    "git": {"depth": 1},
                },
            },
        },
    )

    cli(["fmt", "--file", str(config_file), "--style", "verbose", "--write"])
    after_verbose = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert after_verbose == {
        "~/code/": {
            "configured": {
                "repo": "git+https://github.com/django/django.git",
                "vcs": "git",
                "remotes": {"origin": "https://github.com/django/django.git"},
                "working_copy": {"branch": "main", "sync": {"dirty": "preserve"}},
                "git": {"depth": 1},
            },
            "plain": {
                "repo": "git+https://github.com/pallets/flask.git",
                "vcs": "git",
                "remotes": {"origin": "https://github.com/pallets/flask.git"},
            },
        },
    }

    cli(["fmt", "--file", str(config_file), "--style", "standard", "--write"])
    after_standard = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert after_standard == {
        "~/code/": {
            "configured": {
                "repo": "git+https://github.com/django/django.git",
                "working_copy": {"branch": "main", "sync": {"dirty": "preserve"}},
                "git": {"depth": 1},
            },
            "plain": {"repo": "git+https://github.com/pallets/flask.git"},
        },
    }

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        cli(["fmt", "--file", str(config_file), "--style", "concise", "--write"])
    after_concise = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert after_concise == {
        "~/code/": {
            "configured": {
                "repo": "git+https://github.com/django/django.git",
                "working_copy": {"branch": "main", "sync": {"dirty": "preserve"}},
                "git": {"depth": 1},
            },
            "plain": "git+https://github.com/pallets/flask.git",
        },
    }
    assert any("'configured' has extra keys" in r.getMessage() for r in caplog.records)


def test_fmt_style_verbose_svn_valid_for_sync_project(
    tmp_path: pathlib.Path,
) -> None:
    """--style verbose omits remotes on svn entries so sync backends construct."""
    from libvcs.sync.svn import SvnSync

    from vcspull._internal.sync import create_sync_project
    from vcspull.config import extract_repos, load_configs, save_config_yaml

    config_file = tmp_path / "svn.yaml"
    save_config_yaml(
        config_file,
        {
            str(tmp_path / "ws"): {
                "mysvn": "svn+https://svn.example.com/repos/project/trunk",
            },
        },
    )

    cli(["fmt", "--file", str(config_file), "--style", "verbose", "--write"])

    raw = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    ws_key = next(iter(raw))
    assert raw[ws_key]["mysvn"] == {
        "repo": "svn+https://svn.example.com/repos/project/trunk",
        "vcs": "svn",
    }

    loaded = load_configs([config_file])
    assert len(loaded) == 1
    assert "remotes" not in loaded[0]
    extracted = extract_repos(raw)
    assert len(extracted) == 1
    assert "remotes" not in extracted[0]
    project = create_sync_project(loaded[0], vcs="svn")
    assert isinstance(project, SvnSync)


def test_fmt_style_verbose_reads_local_git_remotes_and_concise_preserves_upstream(
    tmp_path: pathlib.Path,
    create_git_remote_repo: CreateRepoFn,
    caplog: LogCaptureFixture,
) -> None:
    """Verbose reads local git remotes and concise preserves upstream."""
    import subprocess

    from vcspull.config import save_config_yaml

    origin_remote = create_git_remote_repo()
    upstream_remote = create_git_remote_repo()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    checkout = workspace / "myrepo"
    origin_url = f"file://{origin_remote}"
    upstream_url = f"file://{upstream_remote}"

    subprocess.run(
        ["git", "clone", "-q", origin_url, str(checkout)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(checkout), "remote", "add", "upstream", upstream_url],
        check=True,
        capture_output=True,
    )

    config_file = tmp_path / "repos.yaml"
    save_config_yaml(
        config_file,
        {str(workspace): {"myrepo": f"git+{origin_url}"}},
    )

    cli(["fmt", "--file", str(config_file), "--style", "verbose", "--write"])
    verbose_data = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    ws_key = next(iter(verbose_data))
    assert verbose_data[ws_key]["myrepo"] == {
        "repo": f"git+{origin_url}",
        "vcs": "git",
        "remotes": {
            "origin": origin_url,
            "upstream": upstream_url,
        },
    }

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        cli(["fmt", "--file", str(config_file), "--style", "concise", "--write"])
    concise_data = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert concise_data[ws_key]["myrepo"]["remotes"]["upstream"] == upstream_url
    assert any("'myrepo' has extra keys" in r.getMessage() for r in caplog.records)


def test_fmt_removes_redundant_self_alias_notes_shared_and_keeps_concise_alias(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``fmt`` drops unpinned self-aliases, notes shared, and keeps concise alias."""
    monkeypatch.setenv("HOME", str(tmp_path))
    config_file = tmp_path / ".vcspull.yaml"
    save_config_yaml(
        config_file,
        {
            "~/work/": {
                "docs": {
                    "repo": "git+https://example.com/docs.git",
                    "alias": "docs",
                },
                "pinned_self": {
                    "repo": "git+https://example.com/pinned.git",
                    "alias": "pinned_self",
                    "pin": True,
                },
                "lt_docs": {
                    "url": "git+https://example.com/lt-docs.git",
                    "alias": "shared-handle",
                },
                "other_docs": {
                    "repo": "git+https://example.com/other.git",
                    "alias": "shared-handle",
                },
            },
        },
    )

    caplog.set_level(logging.INFO)
    cli(["fmt", "-f", str(config_file), "--style", "concise", "--write"])
    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "Redundant alias 'docs' on 'docs' will be removed" in messages
    assert "Notes" in messages
    assert "handle 'shared-handle' is shared by 2 entries in this file" in messages
    assert "Redundant alias 'pinned_self' on 'pinned_self' stays" in messages
    assert "has extra keys" not in messages

    formatted = yaml.safe_load(config_file.read_text(encoding="utf-8"))["~/work/"]
    assert formatted["docs"] == "git+https://example.com/docs.git"
    assert formatted["pinned_self"]["alias"] == "pinned_self"
    assert formatted["lt_docs"] == {
        "repo": "git+https://example.com/lt-docs.git",
        "alias": "shared-handle",
    }

    plain_file = tmp_path / "plain.yaml"
    write_config(
        plain_file,
        "~/work/:\n"
        "  docs:\n"
        "    repo: git+https://example.com/docs.git\n"
        "    alias: docs\n"
        "~/work/:\n"
        "  docs:\n"
        "    repo: git+https://example.com/docs-v2.git\n"
        "    alias: dropped-docs\n",
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="vcspull.cli.fmt"):
        cli(["fmt", "--file", str(plain_file), "--write"])
    plain_msgs = [r.getMessage() for r in caplog.records]
    assert any(
        "alias 'dropped-docs' on the later definition of 'docs' will be dropped" in m
        for m in plain_msgs
    )
    plain_written = yaml.safe_load(plain_file.read_text(encoding="utf-8"))["~/work/"]
    assert plain_written["docs"] == {"repo": "git+https://example.com/docs.git"}


@pytest.mark.parametrize("suffix", ["yaml", "json"])
def test_fmt_keeps_text_readable(suffix: str, tmp_path: pathlib.Path) -> None:
    """Names outside ASCII are written as they were typed."""
    config_file = tmp_path / f"repos.{suffix}"
    content = {"~/código/": {"日本語": {"repo": "git+https://example.com/a.git"}}}
    config_file.write_text(
        json.dumps(content, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    cli(["fmt", "--write", "--style", "concise", "--file", str(config_file)])

    text = config_file.read_text(encoding="utf-8")
    assert "~/código/" in text
    assert "日本語" in text
    assert yaml.safe_load(text) == {
        "~/código/": {"日本語": "git+https://example.com/a.git"}
    }
