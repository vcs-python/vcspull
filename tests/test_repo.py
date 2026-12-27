"""Tests for placing config dicts into :py:class:`Project` objects."""

from __future__ import annotations

import typing as t

from libvcs import BaseSync, GitSync, HgSync, SvnSync
from libvcs._internal.shortcuts import create_project

from vcspull.config import filter_repos

from .fixtures import example as fixtures

if t.TYPE_CHECKING:
    import pathlib


def test_filter_dir() -> None:
    """`filter_repos` filter by dir."""
    repo_list = filter_repos(fixtures.config_dict_expanded, path="*github_project*")

    assert len(repo_list) == 1
    for r in repo_list:
        assert r["name"] == "kaptan"


def test_filter_returns_each_repo_once() -> None:
    """A repository that matches two patterns is not returned twice."""
    [repo] = filter_repos(fixtures.config_dict_expanded, path="*github_project*")

    assert filter_repos(
        fixtures.config_dict_expanded, path="*github_project*", name=repo["name"]
    ) == [repo]


def test_filter_dir_exact_repo_path() -> None:
    """`filter_repos` filter by exact full repo path (e.g. after zsh glob expansion)."""
    repo_list = filter_repos(
        fixtures.config_dict_expanded,
        path="/home/me/myproject/github_projects/kaptan",
    )
    assert len(repo_list) == 1
    assert repo_list[0]["name"] == "kaptan"


def test_filter_dir_workspace_root_trailing_slash() -> None:
    """`filter_repos` filter by workspace root path with trailing slash."""
    repo_list = filter_repos(
        fixtures.config_dict_expanded,
        path="/home/me/myproject/github_projects/",
    )
    assert len(repo_list) == 1
    assert repo_list[0]["name"] == "kaptan"


def test_filter_name() -> None:
    """`filter_repos` filter by name."""
    repo_list = filter_repos(fixtures.config_dict_expanded, name=".vim")

    assert len(repo_list) == 1
    for r in repo_list:
        assert r["name"] == ".vim"


def test_filter_vcs() -> None:
    """`filter_repos` filter by vcs remote url."""
    repo_list = filter_repos(fixtures.config_dict_expanded, vcs_url="*kernel.org*")

    assert len(repo_list) == 1
    for r in repo_list:
        assert r["name"] == "linux"


def test_to_dictlist() -> None:
    """`filter_repos` pulls the repos in dict format from the config."""
    repo_list = filter_repos(fixtures.config_dict_expanded)

    for r in repo_list:
        assert isinstance(r, dict)
        assert "name" in r
        assert "parent_dir" in r
        assert "url" in r
        assert "vcs" in r

        if "remotes" in r:
            assert isinstance(r["remotes"], list)
            for remote in r["remotes"]:
                assert isinstance(remote, dict)
                assert remote == "remote_name"
                assert remote == "url"


def test_vcs_url_scheme_to_object(tmp_path: pathlib.Path) -> None:
    """Verify `url` return {Git,Mercurial,Subversion}Project.

    :class:`GitSync`, :class:`HgSync` or :class:`SvnSync`
    object based on the pip-style URL scheme.

    """
    git_repo = create_project(
        vcs="git",
        url="git+git://git.myproject.org/MyProject.git@da39a3ee5e6b4b",
        path=str(tmp_path / "myproject1"),
    )

    # TODO cwd and name if duplicated should give an error

    assert isinstance(git_repo, GitSync)
    assert isinstance(git_repo, BaseSync)

    hg_repo = create_project(
        vcs="hg",
        url="hg+https://hg.myproject.org/MyProject#egg=MyProject",
        path=str(tmp_path / "myproject2"),
    )

    assert isinstance(hg_repo, HgSync)
    assert isinstance(hg_repo, BaseSync)

    svn_repo = create_project(
        vcs="svn",
        url="svn+svn://svn.myproject.org/svn/MyProject#egg=MyProject",
        path=str(tmp_path / "myproject3"),
    )

    assert isinstance(svn_repo, SvnSync)
    assert isinstance(svn_repo, BaseSync)


def test_to_repo_objects(tmp_path: pathlib.Path) -> None:
    """:py:obj:`dict` objects into Project objects."""
    repo_list = filter_repos(fixtures.config_dict_expanded, name="*")
    assert repo_list
    for repo_dict in repo_list:
        path = tmp_path / repo_dict["name"]
        configured_remotes = repo_dict.get("remotes")
        project: GitSync | HgSync | SvnSync
        if configured_remotes:
            assert repo_dict["vcs"] == "git"
            project = create_project(
                vcs="git", url=repo_dict["url"], path=path, remotes=configured_remotes
            )
        else:
            project = create_project(
                vcs=repo_dict["vcs"], url=repo_dict["url"], path=path
            )

        assert isinstance(project, BaseSync)
        assert project.repo_name == repo_dict["name"]
        assert project.path == path
        assert project.url == repo_dict["url"].partition("+")[2]

        if isinstance(project, GitSync) and configured_remotes:
            for name, expected in configured_remotes.items():
                actual = project._remotes[name]
                assert actual.fetch_url == expected.fetch_url
                assert actual.push_url == expected.push_url
