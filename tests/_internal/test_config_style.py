"""Tests for vcspull._internal.config_style."""

from __future__ import annotations

import typing as t

import pytest

from vcspull._internal.config_style import (
    _extract_url,
    _has_extra_keys,
    _infer_vcs_from_url,
    _read_git_remotes,
    _strip_vcs_prefix,
    apply_config_style,
    format_repo_entry,
    restyle_repo_entry,
)
from vcspull.types import ConfigStyle, RawRepoEntry, RepoEntryDict

if t.TYPE_CHECKING:
    import pathlib

    from syrupy.assertion import SnapshotAssertion


# ---------------------------------------------------------------------------
# _infer_vcs_from_url
# ---------------------------------------------------------------------------


class InferVcsFixture(t.NamedTuple):
    """Fixture for VCS inference from URL prefix."""

    test_id: str
    url: str
    expected: str | None


INFER_VCS_FIXTURES: list[InferVcsFixture] = [
    InferVcsFixture("git-https", "git+https://github.com/u/r.git", "git"),
    InferVcsFixture("git-ssh", "git+ssh://git@github.com/u/r.git", "git"),
    InferVcsFixture("hg-https", "hg+https://hg.example.com/repo", "hg"),
    InferVcsFixture("svn-https", "svn+https://svn.example.com/repo", "svn"),
    InferVcsFixture("no-prefix-https", "https://github.com/u/r.git", None),
    InferVcsFixture("no-prefix-ssh", "git@github.com:u/r.git", None),
    InferVcsFixture("empty", "", None),
]


@pytest.mark.parametrize(
    list(InferVcsFixture._fields),
    INFER_VCS_FIXTURES,
    ids=[f.test_id for f in INFER_VCS_FIXTURES],
)
def test_infer_vcs_from_url(test_id: str, url: str, expected: str | None) -> None:
    """VCS type should be correctly inferred from URL prefix."""
    del test_id
    assert _infer_vcs_from_url(url) == expected


# ---------------------------------------------------------------------------
# _strip_vcs_prefix
# ---------------------------------------------------------------------------


class StripPrefixFixture(t.NamedTuple):
    """Fixture for VCS prefix stripping."""

    test_id: str
    url: str
    expected: str


STRIP_PREFIX_FIXTURES: list[StripPrefixFixture] = [
    StripPrefixFixture(
        "git-prefix", "git+https://github.com/u/r.git", "https://github.com/u/r.git"
    ),
    StripPrefixFixture(
        "hg-prefix", "hg+https://hg.example.com/repo", "https://hg.example.com/repo"
    ),
    StripPrefixFixture(
        "no-prefix", "https://github.com/u/r.git", "https://github.com/u/r.git"
    ),
]


@pytest.mark.parametrize(
    list(StripPrefixFixture._fields),
    STRIP_PREFIX_FIXTURES,
    ids=[f.test_id for f in STRIP_PREFIX_FIXTURES],
)
def test_strip_vcs_prefix(test_id: str, url: str, expected: str) -> None:
    """VCS prefix should be stripped correctly."""
    del test_id
    assert _strip_vcs_prefix(url) == expected


# ---------------------------------------------------------------------------
# _extract_url / _has_extra_keys
# ---------------------------------------------------------------------------


def test_extract_url_from_string() -> None:
    """URL extraction from a string entry returns the string itself."""
    assert (
        _extract_url("git+https://github.com/u/r.git")
        == "git+https://github.com/u/r.git"
    )


def test_extract_url_from_repo_dict() -> None:
    """URL extraction from a dict entry with 'repo' key."""
    assert (
        _extract_url({"repo": "git+https://github.com/u/r.git"})
        == "git+https://github.com/u/r.git"
    )


def test_extract_url_from_url_dict() -> None:
    """URL extraction from a dict entry with 'url' key."""
    assert (
        _extract_url({"url": "git+https://github.com/u/r.git"})
        == "git+https://github.com/u/r.git"
    )


class HasExtraKeysFixture(t.NamedTuple):
    """Fixture for _has_extra_keys."""

    test_id: str
    repo_data: RawRepoEntry
    expected: bool


HAS_EXTRA_KEYS_FIXTURES: list[HasExtraKeysFixture] = [
    HasExtraKeysFixture("string", "git+https://github.com/u/r.git", False),
    HasExtraKeysFixture("standard", {"repo": "url"}, False),
    HasExtraKeysFixture(
        "redundant-vcs-and-origin",
        {
            "repo": "git+https://github.com/u/r.git",
            "vcs": "git",
            "remotes": {"origin": "https://github.com/u/r.git"},
        },
        False,
    ),
    HasExtraKeysFixture(
        "redundant-structured-origin",
        {
            "repo": "git+https://github.com/u/r.git",
            "remotes": {
                "origin": {
                    "fetch_url": "https://github.com/u/r.git",
                    "push_url": "https://github.com/u/r.git",
                },
            },
        },
        False,
    ),
    HasExtraKeysFixture(
        "redundant-svn-vcs",
        {"repo": "svn+https://svn.example.com/repo", "vcs": "svn"},
        False,
    ),
    HasExtraKeysFixture(
        "bare-url-needs-vcs",
        {"repo": "svn://svn.example.com/repo", "vcs": "svn"},
        True,
    ),
    HasExtraKeysFixture(
        "bare-https-explicit-vcs",
        {"repo": "https://github.com/u/r.git", "vcs": "git"},
        True,
    ),
    HasExtraKeysFixture(
        "distinct-origin-url",
        {
            "repo": "git+https://github.com/u/r.git",
            "remotes": {"origin": "https://github.com/fork/r.git"},
        },
        True,
    ),
    HasExtraKeysFixture(
        "distinct-origin-push-url",
        {
            "repo": "git+https://github.com/u/r.git",
            "remotes": {
                "origin": {
                    "fetch_url": "https://github.com/u/r.git",
                    "push_url": "git@github.com:u/r.git",
                },
            },
        },
        True,
    ),
    HasExtraKeysFixture(
        "additional-upstream-remote",
        {
            "repo": "git+https://github.com/u/r.git",
            "remotes": {
                "origin": "https://github.com/u/r.git",
                "upstream": "https://github.com/up/r.git",
            },
        },
        True,
    ),
    HasExtraKeysFixture(
        "shell-command-after",
        {"repo": "url", "shell_command_after": "make"},
        True,
    ),
]


@pytest.mark.parametrize(
    list(HasExtraKeysFixture._fields),
    HAS_EXTRA_KEYS_FIXTURES,
    ids=[f.test_id for f in HAS_EXTRA_KEYS_FIXTURES],
)
def test_has_extra_keys(
    test_id: str,
    repo_data: RawRepoEntry,
    expected: bool,
) -> None:
    """_has_extra_keys ignores redundant vcs/origin keys and flags custom ones."""
    del test_id
    assert _has_extra_keys(repo_data) is expected


# ---------------------------------------------------------------------------
# _read_git_remotes
# ---------------------------------------------------------------------------


def test_read_git_remotes_nonexistent_path() -> None:
    """Reading remotes from a non-existent path returns None."""
    import pathlib

    assert _read_git_remotes(pathlib.Path("/nonexistent/path/unlikely")) is None


# ---------------------------------------------------------------------------
# format_repo_entry
# ---------------------------------------------------------------------------


class FormatRepoEntryFixture(t.NamedTuple):
    """Fixture for format_repo_entry."""

    test_id: str
    url: str
    style: ConfigStyle
    expected: RawRepoEntry


FORMAT_REPO_ENTRY_FIXTURES: list[FormatRepoEntryFixture] = [
    FormatRepoEntryFixture(
        "concise-git-https",
        "git+https://github.com/u/r.git",
        ConfigStyle.CONCISE,
        "git+https://github.com/u/r.git",
    ),
    FormatRepoEntryFixture(
        "standard-git-https",
        "git+https://github.com/u/r.git",
        ConfigStyle.STANDARD,
        {"repo": "git+https://github.com/u/r.git"},
    ),
    FormatRepoEntryFixture(
        "verbose-git-https",
        "git+https://github.com/u/r.git",
        ConfigStyle.VERBOSE,
        {
            "repo": "git+https://github.com/u/r.git",
            "vcs": "git",
            "remotes": {"origin": "https://github.com/u/r.git"},
        },
    ),
    FormatRepoEntryFixture(
        "verbose-hg",
        "hg+https://hg.example.com/repo",
        ConfigStyle.VERBOSE,
        {
            "repo": "hg+https://hg.example.com/repo",
            "vcs": "hg",
            "remotes": {"origin": "https://hg.example.com/repo"},
        },
    ),
    FormatRepoEntryFixture(
        "verbose-svn",
        "svn+https://svn.example.com/repo",
        ConfigStyle.VERBOSE,
        {
            "repo": "svn+https://svn.example.com/repo",
            "vcs": "svn",
        },
    ),
    FormatRepoEntryFixture(
        "concise-ssh",
        "git@github.com:u/r.git",
        ConfigStyle.CONCISE,
        "git@github.com:u/r.git",
    ),
    FormatRepoEntryFixture(
        "standard-ssh",
        "git@github.com:u/r.git",
        ConfigStyle.STANDARD,
        {"repo": "git@github.com:u/r.git"},
    ),
    FormatRepoEntryFixture(
        "verbose-no-vcs-prefix",
        "https://github.com/u/r.git",
        ConfigStyle.VERBOSE,
        {
            "repo": "https://github.com/u/r.git",
            "remotes": {"origin": "https://github.com/u/r.git"},
        },
    ),
]


@pytest.mark.parametrize(
    list(FormatRepoEntryFixture._fields),
    FORMAT_REPO_ENTRY_FIXTURES,
    ids=[f.test_id for f in FORMAT_REPO_ENTRY_FIXTURES],
)
def test_format_repo_entry(
    test_id: str,
    url: str,
    style: ConfigStyle,
    expected: RawRepoEntry,
) -> None:
    """format_repo_entry should produce the correct entry for each style."""
    del test_id
    result = format_repo_entry(url, style=style)
    assert result == expected


# ---------------------------------------------------------------------------
# restyle_repo_entry
# ---------------------------------------------------------------------------


class RestyleRepoEntryFixture(t.NamedTuple):
    """Fixture for restyle_repo_entry."""

    test_id: str
    repo_data: RawRepoEntry
    style: ConfigStyle
    expected_entry: RawRepoEntry
    expect_warnings: bool


RESTYLE_FIXTURES: list[RestyleRepoEntryFixture] = [
    RestyleRepoEntryFixture(
        "concise-to-standard",
        "git+https://github.com/u/r.git",
        ConfigStyle.STANDARD,
        {"repo": "git+https://github.com/u/r.git"},
        False,
    ),
    RestyleRepoEntryFixture(
        "standard-to-concise",
        {"repo": "git+https://github.com/u/r.git"},
        ConfigStyle.CONCISE,
        "git+https://github.com/u/r.git",
        False,
    ),
    RestyleRepoEntryFixture(
        "standard-to-verbose",
        {"repo": "git+https://github.com/u/r.git"},
        ConfigStyle.VERBOSE,
        {
            "repo": "git+https://github.com/u/r.git",
            "vcs": "git",
            "remotes": {"origin": "https://github.com/u/r.git"},
        },
        False,
    ),
    RestyleRepoEntryFixture(
        "verbose-to-concise-with-extras-warns",
        {
            "repo": "git+https://github.com/u/r.git",
            "remotes": {"origin": "https://github.com/u/r.git"},
            "shell_command_after": "make install",
        },
        ConfigStyle.CONCISE,
        {
            "repo": "git+https://github.com/u/r.git",
            "remotes": {"origin": "https://github.com/u/r.git"},
            "shell_command_after": "make install",
        },
        True,
    ),
    RestyleRepoEntryFixture(
        "verbose-to-standard-preserves-extras",
        {
            "repo": "git+https://github.com/u/r.git",
            "remotes": {"origin": "url"},
            "shell_command_after": "make",
        },
        ConfigStyle.STANDARD,
        {
            "repo": "git+https://github.com/u/r.git",
            "remotes": {"origin": "url"},
            "shell_command_after": "make",
        },
        False,
    ),
    RestyleRepoEntryFixture(
        "concise-to-verbose",
        "git+https://github.com/u/r.git",
        ConfigStyle.VERBOSE,
        {
            "repo": "git+https://github.com/u/r.git",
            "vcs": "git",
            "remotes": {"origin": "https://github.com/u/r.git"},
        },
        False,
    ),
    RestyleRepoEntryFixture(
        "url-key-to-standard",
        {"url": "git+https://github.com/u/r.git"},
        ConfigStyle.STANDARD,
        {"repo": "git+https://github.com/u/r.git"},
        False,
    ),
    RestyleRepoEntryFixture(
        "url-key-to-verbose-drops-redundant-url",
        {"url": "git+https://github.com/u/r.git"},
        ConfigStyle.VERBOSE,
        {
            "repo": "git+https://github.com/u/r.git",
            "vcs": "git",
            "remotes": {"origin": "https://github.com/u/r.git"},
        },
        False,
    ),
    RestyleRepoEntryFixture(
        "canonical-working-copy-and-git-to-concise-warns",
        {
            "repo": "git+https://github.com/u/r.git",
            "working_copy": {"branch": "main"},
            "git": {"depth": 1},
        },
        ConfigStyle.CONCISE,
        {
            "repo": "git+https://github.com/u/r.git",
            "working_copy": {"branch": "main"},
            "git": {"depth": 1},
        },
        True,
    ),
    RestyleRepoEntryFixture(
        "canonical-blocks-and-structured-remotes-to-verbose",
        {
            "repo": "git+https://github.com/u/r.git",
            "working_copy": {"branch": "main"},
            "git": {"depth": 1},
            "pin": {"import": True},
            "remotes": {
                "origin": {
                    "fetch_url": "https://github.com/u/r.git",
                    "push_url": "git@github.com:u/r.git",
                },
            },
        },
        ConfigStyle.VERBOSE,
        {
            "repo": "git+https://github.com/u/r.git",
            "vcs": "git",
            "working_copy": {"branch": "main"},
            "git": {"depth": 1},
            "pin": {"import": True},
            "remotes": {
                "origin": {
                    "fetch_url": "https://github.com/u/r.git",
                    "push_url": "git@github.com:u/r.git",
                },
            },
        },
        False,
    ),
    RestyleRepoEntryFixture(
        "verbose-to-standard",
        {
            "repo": "git+https://github.com/u/r.git",
            "vcs": "git",
            "remotes": {"origin": "https://github.com/u/r.git"},
        },
        ConfigStyle.STANDARD,
        {"repo": "git+https://github.com/u/r.git"},
        False,
    ),
    RestyleRepoEntryFixture(
        "verbose-to-concise",
        {
            "repo": "git+https://github.com/u/r.git",
            "vcs": "git",
            "remotes": {"origin": "https://github.com/u/r.git"},
        },
        ConfigStyle.CONCISE,
        "git+https://github.com/u/r.git",
        False,
    ),
    RestyleRepoEntryFixture(
        "verbose-hg-to-concise",
        {
            "repo": "hg+https://hg.example.com/repo",
            "vcs": "hg",
            "remotes": {"origin": "https://hg.example.com/repo"},
        },
        ConfigStyle.CONCISE,
        "hg+https://hg.example.com/repo",
        False,
    ),
    RestyleRepoEntryFixture(
        "verbose-svn-to-concise",
        {
            "repo": "svn+https://svn.example.com/repo",
            "vcs": "svn",
        },
        ConfigStyle.CONCISE,
        "svn+https://svn.example.com/repo",
        False,
    ),
    RestyleRepoEntryFixture(
        "verbose-with-extras-to-standard-strips-redundant",
        {
            "repo": "git+https://github.com/u/r.git",
            "vcs": "git",
            "remotes": {"origin": "https://github.com/u/r.git"},
            "working_copy": {"branch": "main", "sync": {"dirty": "preserve"}},
            "git": {"depth": 1},
        },
        ConfigStyle.STANDARD,
        {
            "repo": "git+https://github.com/u/r.git",
            "working_copy": {"branch": "main", "sync": {"dirty": "preserve"}},
            "git": {"depth": 1},
        },
        False,
    ),
    RestyleRepoEntryFixture(
        "verbose-with-upstream-to-standard-keeps-remotes",
        {
            "repo": "git+https://github.com/u/r.git",
            "vcs": "git",
            "remotes": {
                "origin": "https://github.com/u/r.git",
                "upstream": "https://github.com/up/r.git",
            },
        },
        ConfigStyle.STANDARD,
        {
            "repo": "git+https://github.com/u/r.git",
            "remotes": {
                "origin": "https://github.com/u/r.git",
                "upstream": "https://github.com/up/r.git",
            },
        },
        False,
    ),
    RestyleRepoEntryFixture(
        "verbose-with-upstream-to-concise-warns",
        {
            "repo": "git+https://github.com/u/r.git",
            "vcs": "git",
            "remotes": {
                "origin": "https://github.com/u/r.git",
                "upstream": "https://github.com/up/r.git",
            },
        },
        ConfigStyle.CONCISE,
        {
            "repo": "git+https://github.com/u/r.git",
            "vcs": "git",
            "remotes": {
                "origin": "https://github.com/u/r.git",
                "upstream": "https://github.com/up/r.git",
            },
        },
        True,
    ),
    RestyleRepoEntryFixture(
        "bare-url-with-vcs-to-standard-keeps-vcs",
        {"repo": "svn://svn.example.com/repo", "vcs": "svn"},
        ConfigStyle.STANDARD,
        {"repo": "svn://svn.example.com/repo", "vcs": "svn"},
        False,
    ),
    RestyleRepoEntryFixture(
        "bare-url-with-vcs-to-concise-warns",
        {"repo": "svn://svn.example.com/repo", "vcs": "svn"},
        ConfigStyle.CONCISE,
        {"repo": "svn://svn.example.com/repo", "vcs": "svn"},
        True,
    ),
    RestyleRepoEntryFixture(
        "bare-url-with-svn-vcs-to-verbose-no-remotes",
        {"repo": "svn://svn.example.com/repo", "vcs": "svn"},
        ConfigStyle.VERBOSE,
        {"repo": "svn://svn.example.com/repo", "vcs": "svn"},
        False,
    ),
]


@pytest.mark.parametrize(
    list(RestyleRepoEntryFixture._fields),
    RESTYLE_FIXTURES,
    ids=[f.test_id for f in RESTYLE_FIXTURES],
)
def test_restyle_repo_entry(
    test_id: str,
    repo_data: RawRepoEntry,
    style: ConfigStyle,
    expected_entry: RawRepoEntry,
    expect_warnings: bool,
) -> None:
    """Restyle converts entries correctly and warns on lossy conversions."""
    del test_id
    entry, warnings = restyle_repo_entry("testrepo", repo_data, style=style)
    assert entry == expected_entry
    if expect_warnings:
        assert len(warnings) > 0
    else:
        assert warnings == []


# ---------------------------------------------------------------------------
# apply_config_style
# ---------------------------------------------------------------------------


def test_apply_config_style_to_standard(snapshot_json: SnapshotAssertion) -> None:
    """apply_config_style should convert concise entries to standard."""
    config = {
        "~/code/": {
            "flask": "git+https://github.com/pallets/flask.git",
            "django": "git+https://github.com/django/django.git",
        },
    }
    styled, count, warnings = apply_config_style(config, style=ConfigStyle.STANDARD)
    assert count == 2
    assert warnings == []
    assert styled == snapshot_json


def test_apply_config_style_to_concise(snapshot_json: SnapshotAssertion) -> None:
    """apply_config_style should convert standard entries to concise."""
    config = {
        "~/code/": {
            "flask": {"repo": "git+https://github.com/pallets/flask.git"},
            "django": {"repo": "git+https://github.com/django/django.git"},
        },
    }
    styled, count, warnings = apply_config_style(config, style=ConfigStyle.CONCISE)
    assert count == 2
    assert warnings == []
    assert styled == snapshot_json


def test_apply_config_style_to_verbose(snapshot_json: SnapshotAssertion) -> None:
    """apply_config_style should convert standard entries to verbose."""
    config = {
        "~/code/": {
            "flask": {"repo": "git+https://github.com/pallets/flask.git"},
        },
    }
    styled, count, warnings = apply_config_style(config, style=ConfigStyle.VERBOSE)
    assert count == 1
    assert warnings == []
    assert styled == snapshot_json


def test_apply_config_style_warns_on_lossy_concise() -> None:
    """apply_config_style should warn when converting verbose→concise with extras."""
    config = {
        "~/code/": {
            "flask": {
                "repo": "git+https://github.com/pallets/flask.git",
                "shell_command_after": "pip install -e .",
            },
        },
    }
    styled, count, warnings = apply_config_style(config, style=ConfigStyle.CONCISE)
    assert count == 0  # Entry unchanged due to warning
    assert len(warnings) == 1
    assert "extra keys" in warnings[0]
    # Original entry preserved
    assert isinstance(styled["~/code/"]["flask"], dict)


def test_apply_config_style_no_changes_when_already_styled() -> None:
    """No changes should be reported when config is already in target style."""
    config = {
        "~/code/": {
            "flask": {"repo": "git+https://github.com/pallets/flask.git"},
        },
    }
    _styled, count, warnings = apply_config_style(config, style=ConfigStyle.STANDARD)
    assert count == 0
    assert warnings == []


def test_apply_config_style_non_dict_section_passthrough() -> None:
    """Non-dict workspace sections should pass through unchanged."""
    config: dict[str, dict[str, dict[str, str]] | str] = {
        "~/code/": {
            "flask": {"repo": "url"},
        },
        "metadata": "some-value",
    }
    styled, count, _warnings = apply_config_style(config, style=ConfigStyle.CONCISE)
    assert styled["metadata"] == "some-value"
    assert count == 1  # Only flask changed


def test_restyle_bidirectional_roundtrip_preserves_extra_blocks() -> None:
    """Round-tripping across styles preserves genuine blocks and strips boilerplate."""
    for url in (
        "git+https://github.com/u/r.git",
        "hg+https://hg.example.com/repo",
        "svn+https://svn.example.com/repo",
        "https://github.com/u/r.git",
    ):
        verbose, warns = restyle_repo_entry("r", url, style=ConfigStyle.VERBOSE)
        assert warns == []
        standard, warns = restyle_repo_entry("r", verbose, style=ConfigStyle.STANDARD)
        assert warns == []
        assert standard == {"repo": url}
        concise, warns = restyle_repo_entry("r", verbose, style=ConfigStyle.CONCISE)
        assert warns == []
        assert concise == url

    rich_standard: RepoEntryDict = {
        "repo": "git+https://github.com/u/r.git",
        "working_copy": {"branch": "main", "sync": {"drift": "keep", "dirty": "abort"}},
        "worktrees": [{"dir": "../r-v1", "tag": "v1.0.0"}],
        "git": {"depth": 1},
        "shell_command_after": ["echo done"],
        "metadata": {"team": "core"},
    }
    rich_verbose, warns = restyle_repo_entry(
        "r", rich_standard, style=ConfigStyle.VERBOSE
    )
    assert warns == []
    assert isinstance(rich_verbose, dict)
    assert rich_verbose["vcs"] == "git"
    assert rich_verbose["remotes"] == {"origin": "https://github.com/u/r.git"}
    back_to_standard, warns = restyle_repo_entry(
        "r", rich_verbose, style=ConfigStyle.STANDARD
    )
    assert warns == []
    assert back_to_standard == rich_standard


def test_read_git_remotes_ignores_enclosing_parent_repo(
    tmp_path: pathlib.Path,
) -> None:
    """Uncloned subdirectory inside a parent git checkout does not inherit remotes."""
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "remote", "add", "origin", "https://parent/r.git"],
        check=True,
    )
    uncloned_child = tmp_path / "deps" / "uncloned"
    uncloned_child.mkdir(parents=True)
    assert _read_git_remotes(uncloned_child) is None
