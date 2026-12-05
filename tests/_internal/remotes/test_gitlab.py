"""Tests for vcspull._internal.remotes.gitlab module.

Live fixture catalogue (gitlab.com)
------------------------------------
The live smoke tests target real repos on gitlab.com.  If any fixture is
deleted, use this section to know what to recreate and what each piece tests.

Groups (must exist)
~~~~~~~~~~~~~~~~~~~
vcs-python-group-test
    Top-level group.  Tests org mode and top-level ``with_shared``.
vcs-python-group-test/vcs-python-subgroup-test
    Subgroup at depth 1.  Tests ``--skip-group`` at segment depth 1.
vcs-python-group-test/vcs-python-subgroup-test/vcs-python-subsubgroup-test
    Leaf sub-subgroup.  Tests ``--skip-group`` at segment depth 2 and the
    "no further subgroups" code path.

Repos (4 per group level; minimum 1 each to be useful)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
top-test-repo-{1..4}    in vcs-python-group-test
sub-test-repo-{1..4}    in vcs-python-subgroup-test
subsub-test-repo-{1..4} in vcs-python-subsubgroup-test

Shared projects (external dependency: tony/external-shared-repo)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Shared into vcs-python-group-test:
    Tests ``--with-shared`` on/off (top-level) and ``--skip-group tony``
    (skip by external owner).
Shared into vcs-python-subgroup-test:
    Empirical finding: ``GET /groups/vcs-python-group-test/projects?
    include_subgroups=true&with_shared=true`` does NOT surface subgroup-level
    shares — it only appears when targeting that subgroup directly.

Expected counts (post-cleanup baseline)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
- Org mode, no ``--with-shared``: 12 (4+4+4 owned only)
- Org mode, ``--with-shared``:    13 (+1 top-level share of external-shared-repo)
- ``--skip-group vcs-python-subgroup-test``: 4 (top-level repos only)
- ``--skip-group vcs-python-subsubgroup-test``: 8 (top + sub repos only)
- Subgroup target, ``--with-shared``: 9 (4 sub + 4 subsub + 1 subgroup share)

External dependency note
~~~~~~~~~~~~~~~~~~~~~~~~
``tony/external-shared-repo`` must remain a public project on gitlab.com.
If it is deleted, create a replacement under any accessible namespace and
reshare it into both groups above.  The repo only needs to exist and be
shareable; content does not matter.

"""

from __future__ import annotations

import argparse
import email.message
import io
import json
import logging
import pathlib
import sys
import typing as t
import urllib.error
import urllib.parse
import urllib.request

import pytest
import yaml

from tests._internal.remotes.conftest import MockHTTPResponse
from vcspull._internal.config_reader import ConfigReader
from vcspull._internal.remotes.base import ImportMode, ImportOptions
from vcspull._internal.remotes.gitlab import GitLabImporter
from vcspull.cli.import_cmd._common import _run_import
from vcspull.cli.import_cmd.gitlab import handle_gitlab
from vcspull.config import save_config_yaml


def test_gitlab_fetch_user(
    mock_urlopen: t.Callable[..., None],
    gitlab_user_projects_response: bytes,
) -> None:
    """Test GitLab user project fetching."""
    mock_urlopen([(gitlab_user_projects_response, {}, 200)])
    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.USER, target="testuser")
    repos = list(importer.fetch_repos(options))
    assert len(repos) == 1
    assert repos[0].name == "project1"
    assert repos[0].owner == "testuser"


def test_gitlab_fetch_group(
    mock_urlopen: t.Callable[..., None],
) -> None:
    """Test GitLab group (org) project fetching."""
    response_json = [
        {
            "path": "group-project",
            "name": "Group Project",
            "http_url_to_repo": "https://gitlab.com/testgroup/group-project.git",
            "ssh_url_to_repo": "git@gitlab.com:testgroup/group-project.git",
            "web_url": "https://gitlab.com/testgroup/group-project",
            "description": "Group project",
            "topics": [],
            "star_count": 50,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "testgroup"},
        }
    ]
    mock_urlopen([(json.dumps(response_json).encode(), {}, 200)])
    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.ORG, target="testgroup")
    repos = list(importer.fetch_repos(options))
    assert len(repos) == 1
    assert repos[0].name == "group-project"


def test_gitlab_owner_uses_namespace_full_path(
    mock_urlopen: t.Callable[..., None],
) -> None:
    """Test GitLab owner preserves full namespace path when available."""
    response_json = [
        {
            "path": "group-project",
            "name": "Group Project",
            "path_with_namespace": (
                "vcs-python-group-test/vcs-python-subgroup-test/group-project"
            ),
            "http_url_to_repo": (
                "https://gitlab.com/vcs-python-group-test/"
                "vcs-python-subgroup-test/group-project.git"
            ),
            "ssh_url_to_repo": (
                "git@gitlab.com:vcs-python-group-test/"
                "vcs-python-subgroup-test/group-project.git"
            ),
            "web_url": (
                "https://gitlab.com/vcs-python-group-test/"
                "vcs-python-subgroup-test/group-project"
            ),
            "description": "Group project",
            "topics": [],
            "star_count": 50,
            "archived": False,
            "default_branch": "main",
            "namespace": {
                "path": "vcs-python-subgroup-test",
                "full_path": "vcs-python-group-test/vcs-python-subgroup-test",
            },
        }
    ]
    mock_urlopen([(json.dumps(response_json).encode(), {}, 200)])
    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.ORG, target="vcs-python-group-test")
    repos = list(importer.fetch_repos(options))
    assert len(repos) == 1
    assert repos[0].owner == "vcs-python-group-test/vcs-python-subgroup-test"


def test_gitlab_owner_falls_back_to_path_with_namespace(
    mock_urlopen: t.Callable[..., None],
) -> None:
    """Test owner derivation uses path_with_namespace when full_path is missing."""
    response_json = [
        {
            "path": "group-project",
            "name": "Group Project",
            "path_with_namespace": (
                "vcs-python-group-test/vcs-python-subgroup-test/group-project"
            ),
            "http_url_to_repo": (
                "https://gitlab.com/vcs-python-group-test/"
                "vcs-python-subgroup-test/group-project.git"
            ),
            "ssh_url_to_repo": (
                "git@gitlab.com:vcs-python-group-test/"
                "vcs-python-subgroup-test/group-project.git"
            ),
            "web_url": (
                "https://gitlab.com/vcs-python-group-test/"
                "vcs-python-subgroup-test/group-project"
            ),
            "description": "Group project",
            "topics": [],
            "star_count": 50,
            "archived": False,
            "default_branch": "main",
            "namespace": {
                "path": "vcs-python-subgroup-test",
            },
        }
    ]
    mock_urlopen([(json.dumps(response_json).encode(), {}, 200)])
    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.ORG, target="vcs-python-group-test")
    repos = list(importer.fetch_repos(options))
    assert len(repos) == 1
    assert repos[0].owner == "vcs-python-group-test/vcs-python-subgroup-test"


def test_gitlab_search_requires_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test GitLab search raises error without authentication."""
    from vcspull._internal.remotes.base import AuthenticationError

    # Clear environment variables that could provide a token
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    monkeypatch.delenv("GL_TOKEN", raising=False)
    importer = GitLabImporter(token=None)
    options = ImportOptions(mode=ImportMode.SEARCH, target="test")
    with pytest.raises(AuthenticationError, match="requires authentication"):
        list(importer.fetch_repos(options))


def test_gitlab_search_with_auth(
    mock_urlopen: t.Callable[..., None],
) -> None:
    """Test GitLab search works with authentication."""
    search_response = [
        {
            "path": "search-result",
            "name": "Search Result",
            "http_url_to_repo": "https://gitlab.com/user/search-result.git",
            "ssh_url_to_repo": "git@gitlab.com:user/search-result.git",
            "web_url": "https://gitlab.com/user/search-result",
            "description": "Found",
            "topics": [],
            "star_count": 100,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "user"},
        }
    ]
    mock_urlopen([(json.dumps(search_response).encode(), {}, 200)])
    importer = GitLabImporter(token="test-token")
    options = ImportOptions(mode=ImportMode.SEARCH, target="test")
    repos = list(importer.fetch_repos(options))
    assert len(repos) == 1
    assert repos[0].name == "search-result"


def test_gitlab_importer_is_authenticated_without_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test is_authenticated returns False without token."""
    # Clear environment variables that could provide a token
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    monkeypatch.delenv("GL_TOKEN", raising=False)
    importer = GitLabImporter(token=None)
    assert importer.is_authenticated is False


def test_gitlab_importer_is_authenticated_with_token() -> None:
    """Test is_authenticated returns True with token."""
    importer = GitLabImporter(token="test-token")
    assert importer.is_authenticated is True


def test_gitlab_importer_service_name() -> None:
    """Test service_name property."""
    importer = GitLabImporter()
    assert importer.service_name == "GitLab"


def test_gitlab_uses_private_token_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test GitLab sends PRIVATE-TOKEN header, not Authorization: Bearer.

    GitLab accepts both PRIVATE-TOKEN and Authorization: Bearer, but they
    can return different result sets for private projects in public groups.
    vcspull explicitly uses PRIVATE-TOKEN (via auth_header/auth_prefix
    overrides in GitLabImporter.__init__) for consistent authenticated results.

    If this test fails, check that GitLabImporter still sets:
        auth_header="PRIVATE-TOKEN", auth_prefix=""
    """
    captured_requests: list[urllib.request.Request] = []

    response_json = [
        {
            "path": "test-project",
            "name": "Test Project",
            "http_url_to_repo": "https://gitlab.com/testgroup/test-project.git",
            "ssh_url_to_repo": "git@gitlab.com:testgroup/test-project.git",
            "web_url": "https://gitlab.com/testgroup/test-project",
            "description": "",
            "topics": [],
            "star_count": 0,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "testgroup", "full_path": "testgroup"},
        }
    ]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: capture Request object to inspect auth headers
        captured_requests.append(request)
        return MockHTTPResponse(json.dumps(response_json).encode())

    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter(token="glpat-test123")
    options = ImportOptions(mode=ImportMode.ORG, target="testgroup")
    list(importer.fetch_repos(options))

    assert len(captured_requests) == 1
    req = captured_requests[0]

    # urllib normalizes header names via str.capitalize(): PRIVATE-TOKEN → Private-token
    assert req.get_header("Private-token") == "glpat-test123", (
        "Expected PRIVATE-TOKEN header with bare token value (no Bearer prefix)"
    )
    assert req.get_header("Authorization") is None, (
        "Expected no Authorization header — GitLab uses PRIVATE-TOKEN instead"
    )


def test_gitlab_handles_forked_project(
    mock_urlopen: t.Callable[..., None],
) -> None:
    """Test GitLab correctly identifies forked projects."""
    response_json = [
        {
            "path": "forked-project",
            "name": "Forked Project",
            "http_url_to_repo": "https://gitlab.com/user/forked-project.git",
            "ssh_url_to_repo": "git@gitlab.com:user/forked-project.git",
            "web_url": "https://gitlab.com/user/forked-project",
            "description": "A fork",
            "topics": [],
            "star_count": 5,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "user"},
            "forked_from_project": {"id": 123},
        }
    ]
    mock_urlopen([(json.dumps(response_json).encode(), {}, 200)])
    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.USER, target="user", include_forks=False)
    repos = list(importer.fetch_repos(options))
    # Fork should be filtered out
    assert len(repos) == 0


def test_gitlab_uses_path_not_name(
    mock_urlopen: t.Callable[..., None],
) -> None:
    """Test GitLab uses 'path' for filesystem-safe names, not 'name'."""
    response_json = [
        {
            "path": "my-project",
            "name": "My Project With Spaces",  # This should NOT be used
            "http_url_to_repo": "https://gitlab.com/user/my-project.git",
            "ssh_url_to_repo": "git@gitlab.com:user/my-project.git",
            "web_url": "https://gitlab.com/user/my-project",
            "description": "Project with spaces in name",
            "topics": [],
            "star_count": 10,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "user"},
        }
    ]
    mock_urlopen([(json.dumps(response_json).encode(), {}, 200)])
    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.USER, target="user")
    repos = list(importer.fetch_repos(options))
    assert len(repos) == 1
    assert repos[0].name == "my-project"  # Uses 'path', not 'name'


def test_gitlab_subgroup_url_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that GitLab subgroups are URL-encoded correctly.

    Subgroups use slash notation (e.g., parent/child) which must be
    URL-encoded as %2F in API requests.
    """
    captured_urls: list[str] = []

    response_json = [
        {
            "path": "subgroup-project",
            "name": "Subgroup Project",
            "http_url_to_repo": "https://gitlab.com/parent/child/subgroup-project.git",
            "ssh_url_to_repo": "git@gitlab.com:parent/child/subgroup-project.git",
            "web_url": "https://gitlab.com/parent/child/subgroup-project",
            "description": "Project in subgroup",
            "topics": [],
            "star_count": 10,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "child", "full_path": "parent/child"},
        }
    ]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        captured_urls.append(request.full_url)
        return MockHTTPResponse(json.dumps(response_json).encode())

    # Mock urlopen: capture request URLs to verify subgroup path encoding
    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.ORG, target="parent/child")
    repos = list(importer.fetch_repos(options))

    # Verify the URL was encoded correctly
    assert len(captured_urls) == 1
    assert "parent%2Fchild" in captured_urls[0], (
        f"Expected URL-encoded subgroup path 'parent%2Fchild', got: {captured_urls[0]}"
    )
    assert "/groups/parent%2Fchild/projects" in captured_urls[0]

    # Verify repos were returned
    assert len(repos) == 1
    assert repos[0].name == "subgroup-project"
    assert repos[0].owner == "parent/child"


def test_gitlab_deeply_nested_subgroup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that deeply nested subgroups (multiple slashes) work correctly."""
    captured_urls: list[str] = []

    response_json = [
        {
            "path": "deep-project",
            "name": "Deep Project",
            "http_url_to_repo": "https://gitlab.com/a/b/c/d/deep-project.git",
            "ssh_url_to_repo": "git@gitlab.com:a/b/c/d/deep-project.git",
            "web_url": "https://gitlab.com/a/b/c/d/deep-project",
            "description": "Deeply nested project",
            "topics": [],
            "star_count": 5,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "d", "full_path": "a/b/c/d"},
        }
    ]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        captured_urls.append(request.full_url)
        return MockHTTPResponse(json.dumps(response_json).encode())

    # Mock urlopen: capture request URLs to verify deep nesting path encoding
    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter()
    # Test with 4 levels of nesting: a/b/c/d
    options = ImportOptions(mode=ImportMode.ORG, target="a/b/c/d")
    repos = list(importer.fetch_repos(options))

    # Verify URL encoding - each slash should become %2F
    assert len(captured_urls) == 1
    assert "a%2Fb%2Fc%2Fd" in captured_urls[0], (
        f"Expected URL-encoded path 'a%2Fb%2Fc%2Fd', got: {captured_urls[0]}"
    )

    assert len(repos) == 1
    assert repos[0].name == "deep-project"
    assert repos[0].owner == "a/b/c/d"


def test_gitlab_handles_null_topics(
    mock_urlopen: t.Callable[..., None],
) -> None:
    """Test GitLab handles null topics in API response.

    GitLab API can return "topics": null instead of an empty array.
    dict.get("topics", []) returns None when the key exists with null value,
    causing tuple(None) to crash with TypeError.
    """
    response_json = [
        {
            "path": "null-topics-project",
            "name": "Null Topics Project",
            "http_url_to_repo": "https://gitlab.com/user/null-topics-project.git",
            "ssh_url_to_repo": "git@gitlab.com:user/null-topics-project.git",
            "web_url": "https://gitlab.com/user/null-topics-project",
            "description": "Project with null topics",
            "topics": None,
            "star_count": 10,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "user"},
        }
    ]
    mock_urlopen([(json.dumps(response_json).encode(), {}, 200)])
    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.USER, target="user")
    repos = list(importer.fetch_repos(options))
    assert len(repos) == 1
    assert repos[0].topics == ()


def test_gitlab_archived_param_omitted_when_including(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that archived param is omitted when include_archived=True.

    GitLab API: archived=true returns ONLY archived projects.
    Omitting the param returns all projects (archived + non-archived).
    """
    captured_urls: list[str] = []

    response_json = [
        {
            "path": "project1",
            "name": "Project 1",
            "http_url_to_repo": "https://gitlab.com/user/project1.git",
            "ssh_url_to_repo": "git@gitlab.com:user/project1.git",
            "web_url": "https://gitlab.com/user/project1",
            "description": "Active project",
            "topics": [],
            "star_count": 10,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "user"},
        }
    ]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        captured_urls.append(request.full_url)
        return MockHTTPResponse(json.dumps(response_json).encode())

    # Mock urlopen: capture request URLs to verify archived param is omitted
    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.USER, target="user", include_archived=True)
    list(importer.fetch_repos(options))

    assert len(captured_urls) == 1
    # archived param should NOT be in the URL when include_archived=True
    assert "archived=" not in captured_urls[0], (
        f"Expected no 'archived' param in URL, got: {captured_urls[0]}"
    )


def test_gitlab_archived_param_false_when_excluding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that archived=false is set when include_archived=False."""
    captured_urls: list[str] = []

    response_json = [
        {
            "path": "project1",
            "name": "Project 1",
            "http_url_to_repo": "https://gitlab.com/user/project1.git",
            "ssh_url_to_repo": "git@gitlab.com:user/project1.git",
            "web_url": "https://gitlab.com/user/project1",
            "description": "Active project",
            "topics": [],
            "star_count": 10,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "user"},
        }
    ]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        captured_urls.append(request.full_url)
        return MockHTTPResponse(json.dumps(response_json).encode())

    # Mock urlopen: capture request URLs to verify archived=false is included
    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.USER, target="user", include_archived=False)
    list(importer.fetch_repos(options))

    assert len(captured_urls) == 1
    assert "archived=false" in captured_urls[0], (
        f"Expected 'archived=false' in URL, got: {captured_urls[0]}"
    )


def test_gitlab_search_archived_param_false_when_excluding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that _fetch_search includes archived=false when excluding archived."""
    captured_urls: list[str] = []

    search_response = [
        {
            "path": "search-result",
            "name": "Search Result",
            "http_url_to_repo": "https://gitlab.com/user/search-result.git",
            "ssh_url_to_repo": "git@gitlab.com:user/search-result.git",
            "web_url": "https://gitlab.com/user/search-result",
            "description": "Found",
            "topics": [],
            "star_count": 100,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "user"},
        }
    ]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        captured_urls.append(request.full_url)
        return MockHTTPResponse(json.dumps(search_response).encode())

    # Mock urlopen: capture request URLs to verify search archived=false param
    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter(token="test-token")
    options = ImportOptions(
        mode=ImportMode.SEARCH, target="test", include_archived=False
    )
    list(importer.fetch_repos(options))

    assert len(captured_urls) == 1
    assert "archived=false" in captured_urls[0], (
        f"Expected 'archived=false' in search URL, got: {captured_urls[0]}"
    )


def test_gitlab_search_archived_param_omitted_when_including(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that _fetch_search omits archived param when including archived."""
    captured_urls: list[str] = []

    search_response = [
        {
            "path": "search-result",
            "name": "Search Result",
            "http_url_to_repo": "https://gitlab.com/user/search-result.git",
            "ssh_url_to_repo": "git@gitlab.com:user/search-result.git",
            "web_url": "https://gitlab.com/user/search-result",
            "description": "Found",
            "topics": [],
            "star_count": 100,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "user"},
        }
    ]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        captured_urls.append(request.full_url)
        return MockHTTPResponse(json.dumps(search_response).encode())

    # Mock urlopen: capture request URLs to verify archived param is omitted in search
    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter(token="test-token")
    options = ImportOptions(
        mode=ImportMode.SEARCH, target="test", include_archived=True
    )
    list(importer.fetch_repos(options))

    assert len(captured_urls) == 1
    assert "archived=" not in captured_urls[0], (
        f"Expected no 'archived' param in search URL, got: {captured_urls[0]}"
    )


def test_gitlab_parse_repo_null_namespace(
    mock_urlopen: t.Callable[..., None],
) -> None:
    """Test GitLab _parse_repo handles null namespace without crashing.

    Self-hosted GitLab instances may return ``"namespace": null`` for
    system-level projects. The importer must not raise AttributeError.
    """
    response_json = [
        {
            "path": "my-project",
            "name": "my-project",
            "http_url_to_repo": "https://gitlab.example.com/my-project.git",
            "ssh_url_to_repo": "git@gitlab.example.com:my-project.git",
            "web_url": "https://gitlab.example.com/my-project",
            "description": "Orphaned project",
            "star_count": 0,
            "namespace": None,
            "path_with_namespace": "my-project",
        }
    ]
    mock_urlopen([(json.dumps(response_json).encode(), {}, 200)])
    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.USER, target="testuser")
    repos = list(importer.fetch_repos(options))
    assert len(repos) == 1
    assert repos[0].name == "my-project"
    assert repos[0].owner == ""


# ---------------------------------------------------------------------------
# Rate limit header logging
# ---------------------------------------------------------------------------


class GitLabLogRateLimitFixture(t.NamedTuple):
    """Fixture for GitLabImporter._log_rate_limit test cases."""

    test_id: str
    headers: dict[str, str]
    expected_log_level: str | None
    expected_message_fragment: str | None


GITLAB_LOG_RATE_LIMIT_FIXTURES: list[GitLabLogRateLimitFixture] = [
    GitLabLogRateLimitFixture(
        test_id="low-remaining",
        headers={"ratelimit-remaining": "5", "ratelimit-limit": "600"},
        expected_log_level="warning",
        expected_message_fragment="rate limit low",
    ),
    GitLabLogRateLimitFixture(
        test_id="sufficient-remaining",
        headers={"ratelimit-remaining": "500", "ratelimit-limit": "600"},
        expected_log_level="debug",
        expected_message_fragment="rate limit",
    ),
    GitLabLogRateLimitFixture(
        test_id="non-numeric-remaining",
        headers={"ratelimit-remaining": "unlimited", "ratelimit-limit": "600"},
        expected_log_level=None,
        expected_message_fragment=None,
    ),
    GitLabLogRateLimitFixture(
        test_id="missing-remaining-header",
        headers={"ratelimit-limit": "600"},
        expected_log_level=None,
        expected_message_fragment=None,
    ),
    GitLabLogRateLimitFixture(
        test_id="missing-both-headers",
        headers={},
        expected_log_level=None,
        expected_message_fragment=None,
    ),
]


@pytest.mark.parametrize(
    list(GitLabLogRateLimitFixture._fields),
    GITLAB_LOG_RATE_LIMIT_FIXTURES,
    ids=[f.test_id for f in GITLAB_LOG_RATE_LIMIT_FIXTURES],
)
def test_gitlab_log_rate_limit(
    test_id: str,
    headers: dict[str, str],
    expected_log_level: str | None,
    expected_message_fragment: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test _log_rate_limit handles various GitLab header scenarios."""
    import logging

    caplog.set_level(logging.DEBUG)
    importer = GitLabImporter()
    importer._log_rate_limit(headers)
    if expected_message_fragment is not None:
        assert expected_message_fragment in caplog.text.lower()
    else:
        assert "rate limit" not in caplog.text.lower()


# ---------------------------------------------------------------------------
# Truncation warnings
# ---------------------------------------------------------------------------


def _make_gitlab_project(idx: int) -> dict[str, t.Any]:
    """Create a minimal GitLab project API object for testing."""
    return {
        "path": f"project-{idx}",
        "name": f"Project {idx}",
        "http_url_to_repo": f"https://gitlab.com/user/project-{idx}.git",
        "ssh_url_to_repo": f"git@gitlab.com:user/project-{idx}.git",
        "web_url": f"https://gitlab.com/user/project-{idx}",
        "description": f"Project {idx}",
        "topics": [],
        "star_count": 10,
        "archived": False,
        "default_branch": "main",
        "namespace": {"path": "user", "full_path": "user"},
    }


class TruncationWarningFixture(t.NamedTuple):
    """Fixture for GitLab truncation warning test cases."""

    test_id: str
    limit: int
    num_repos_on_server: int  # total repos to simulate
    x_total_header: str | None  # x-total header value, None to omit
    x_next_page_header: str | None  # x-next-page header, None to omit
    expect_warning: bool
    expected_warning_fragment: str | None


TRUNCATION_WARNING_FIXTURES: list[TruncationWarningFixture] = [
    TruncationWarningFixture(
        test_id="truncated-with-x-total",
        limit=2,
        num_repos_on_server=5,
        x_total_header="5",
        x_next_page_header="2",
        expect_warning=True,
        expected_warning_fragment="showing 2 of 5",
    ),
    TruncationWarningFixture(
        test_id="truncated-without-x-total-with-next-page",
        limit=2,
        num_repos_on_server=5,
        x_total_header=None,
        x_next_page_header="2",
        expect_warning=True,
        expected_warning_fragment="more are available",
    ),
    TruncationWarningFixture(
        test_id="not-truncated-all-fetched",
        limit=100,
        num_repos_on_server=3,
        x_total_header="3",
        x_next_page_header=None,
        expect_warning=False,
        expected_warning_fragment=None,
    ),
    TruncationWarningFixture(
        test_id="truncated-no-headers-but-full-page",
        limit=2,
        num_repos_on_server=5,
        x_total_header=None,
        x_next_page_header=None,
        expect_warning=False,  # no headers = no way to warn
        expected_warning_fragment=None,
    ),
]


@pytest.mark.parametrize(
    list(TruncationWarningFixture._fields),
    TRUNCATION_WARNING_FIXTURES,
    ids=[f.test_id for f in TRUNCATION_WARNING_FIXTURES],
)
def test_gitlab_truncation_warning(
    test_id: str,
    limit: int,
    num_repos_on_server: int,
    x_total_header: str | None,
    x_next_page_header: str | None,
    expect_warning: bool,
    expected_warning_fragment: str | None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test truncation warnings when results exceed --limit."""
    import logging

    caplog.set_level(logging.WARNING)

    repos = [_make_gitlab_project(i) for i in range(num_repos_on_server)]

    # Build response pages with appropriate headers
    page_headers: dict[str, str] = {}
    if x_total_header is not None:
        page_headers["x-total"] = x_total_header
    if x_next_page_header is not None:
        page_headers["x-next-page"] = x_next_page_header

    def urlopen_side_effect(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        return MockHTTPResponse(
            json.dumps(repos).encode(),
            page_headers,
            200,
        )

    # Mock urlopen: return all repos in one page with configured headers
    monkeypatch.setattr("urllib.request.urlopen", urlopen_side_effect)

    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.USER, target="user", limit=limit)
    list(importer.fetch_repos(options))

    if expect_warning:
        assert expected_warning_fragment is not None
        assert expected_warning_fragment in caplog.text.lower()
    else:
        assert "--limit" not in caplog.text.lower()


def test_gitlab_truncation_warning_with_client_filter(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Truncation warning with client filters active uses qualified message."""
    import logging

    caplog.set_level(logging.WARNING)

    repos = [_make_gitlab_project(i) for i in range(5)]
    headers = {"x-total": "5", "x-next-page": "2"}

    def urlopen_side_effect(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        return MockHTTPResponse(json.dumps(repos).encode(), headers, 200)

    # Mock urlopen: return all 5 repos with x-total=5 to trigger truncation path
    monkeypatch.setattr("urllib.request.urlopen", urlopen_side_effect)

    importer = GitLabImporter()
    options = ImportOptions(
        mode=ImportMode.USER, target="user", limit=2, skip_groups=["bots"]
    )
    list(importer.fetch_repos(options))

    assert "server total includes projects excluded" in caplog.text


def test_gitlab_truncation_warning_count_below_limit_with_filters(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Qualified warning fires even when count < limit, if client filters are active.

    Regression test: the count < limit early return in _warn_truncation must
    not suppress the warning when has_client_filters=True.
    """
    import logging

    caplog.set_level(logging.WARNING)

    # _make_group_project has namespace full_path="testgroup";
    # skip_groups=["testgroup"] filters every repo → count=0 < limit=20
    repos = [_make_group_project(f"proj-{i}") for i in range(5)]
    headers = {"x-total": "5"}

    def urlopen_side_effect(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        return MockHTTPResponse(json.dumps(repos).encode(), headers, 200)

    monkeypatch.setattr("urllib.request.urlopen", urlopen_side_effect)

    importer = GitLabImporter()
    options = ImportOptions(
        mode=ImportMode.ORG,
        target="testgroup",
        limit=20,
        skip_groups=["testgroup"],  # owner="testgroup", so all 5 repos are excluded
    )
    list(importer.fetch_repos(options))

    # count=0 < limit=20, but has_client_filters=True → qualified warning should fire
    assert "server total includes projects excluded" in caplog.text


def test_gitlab_truncation_warning_with_min_stars_filter(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Qualified warning fires when min_stars filters repos and server total > count.

    Regression test: min_stars must be included in the has_client_filters gate.
    """
    import logging

    caplog.set_level(logging.WARNING)

    # _make_group_project has star_count=0; min_stars=1 filters all of them out
    repos = [_make_group_project(f"proj-{i}") for i in range(5)]
    headers = {"x-total": "5"}

    def urlopen_side_effect(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        return MockHTTPResponse(json.dumps(repos).encode(), headers, 200)

    monkeypatch.setattr("urllib.request.urlopen", urlopen_side_effect)

    importer = GitLabImporter()
    options = ImportOptions(
        mode=ImportMode.ORG,
        target="testgroup",
        limit=20,
        min_stars=1,  # all repos have 0 stars → all filtered out by filter_repo
    )
    list(importer.fetch_repos(options))

    # min_stars > 0 → has_client_filters=True → qualified warning fires
    assert "server total includes projects excluded" in caplog.text
    assert "--min-stars" in caplog.text


# ---------------------------------------------------------------------------
# with_shared URL parameter tests
# ---------------------------------------------------------------------------


def _make_group_project(name: str = "project1") -> dict[str, t.Any]:
    """Create a minimal GitLab group project API object."""
    return {
        "path": name,
        "name": name,
        "http_url_to_repo": f"https://gitlab.com/testgroup/{name}.git",
        "ssh_url_to_repo": f"git@gitlab.com:testgroup/{name}.git",
        "web_url": f"https://gitlab.com/testgroup/{name}",
        "description": None,
        "topics": [],
        "star_count": 0,
        "archived": False,
        "default_branch": "main",
        "namespace": {"path": "testgroup", "full_path": "testgroup"},
    }


def test_gitlab_with_shared_false_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that with_shared=false is sent to GitLab API in group mode by default."""
    captured_urls: list[str] = []

    response_json = [_make_group_project()]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        captured_urls.append(request.full_url)
        return MockHTTPResponse(json.dumps(response_json).encode())

    # Mock urlopen: verify with_shared=false is sent when not explicitly set
    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.ORG, target="testgroup")
    list(importer.fetch_repos(options))

    assert len(captured_urls) == 1
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(captured_urls[0]).query)
    assert qs.get("with_shared") == ["false"], (
        f"Expected with_shared=false, got: {captured_urls[0]}"
    )


def test_gitlab_with_shared_true_when_flag_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that with_shared=true is sent to GitLab API when with_shared=True."""
    captured_urls: list[str] = []

    response_json = [_make_group_project()]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        captured_urls.append(request.full_url)
        return MockHTTPResponse(json.dumps(response_json).encode())

    # Mock urlopen: verify with_shared=true is sent when explicitly enabled
    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.ORG, target="testgroup", with_shared=True)
    list(importer.fetch_repos(options))

    assert len(captured_urls) == 1
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(captured_urls[0]).query)
    assert qs.get("with_shared") == ["true"], (
        f"Expected with_shared=true, got: {captured_urls[0]}"
    )


def test_gitlab_with_shared_not_sent_in_user_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that with_shared is NOT sent to GitLab API in user mode."""
    captured_urls: list[str] = []

    response_json = [_make_group_project()]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        captured_urls.append(request.full_url)
        return MockHTTPResponse(json.dumps(response_json).encode())

    # Mock urlopen: verify with_shared is absent from user-mode API calls
    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter()
    options = ImportOptions(mode=ImportMode.USER, target="testuser", with_shared=True)
    list(importer.fetch_repos(options))

    assert len(captured_urls) == 1
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(captured_urls[0]).query)
    assert "with_shared" not in qs, (
        f"Expected no with_shared param in user-mode URL, got: {captured_urls[0]}"
    )


def test_gitlab_with_shared_not_sent_in_search_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that with_shared is NOT sent to GitLab API in search mode."""
    captured_urls: list[str] = []

    response_json = [_make_group_project()]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        captured_urls.append(request.full_url)
        return MockHTTPResponse(json.dumps(response_json).encode())

    # Mock urlopen: verify with_shared is absent from search-mode API calls
    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    # Search mode requires authentication; token="fake" satisfies is_authenticated
    importer = GitLabImporter(token="fake")
    options = ImportOptions(
        mode=ImportMode.SEARCH, target="testsearch", with_shared=True
    )
    list(importer.fetch_repos(options))

    assert len(captured_urls) == 1
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(captured_urls[0]).query)
    assert "with_shared" not in qs, (
        f"Expected no with_shared param in search-mode URL, got: {captured_urls[0]}"
    )


# ---------------------------------------------------------------------------
# skip_groups filtering tests
# ---------------------------------------------------------------------------


def test_gitlab_skip_groups_filters_repos(
    mock_urlopen: t.Callable[..., None],
) -> None:
    """Test skip_groups excludes repos whose owner path contains the group segment."""
    response_json: list[dict[str, t.Any]] = [
        {
            "path": "top-repo",
            "name": "top-repo",
            "http_url_to_repo": "https://gitlab.com/testgroup/top-repo.git",
            "ssh_url_to_repo": "git@gitlab.com:testgroup/top-repo.git",
            "web_url": "https://gitlab.com/testgroup/top-repo",
            "description": None,
            "topics": [],
            "star_count": 0,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "testgroup", "full_path": "testgroup"},
        },
        {
            "path": "bots-repo",
            "name": "bots-repo",
            "http_url_to_repo": "https://gitlab.com/testgroup/bots/bots-repo.git",
            "ssh_url_to_repo": "git@gitlab.com:testgroup/bots/bots-repo.git",
            "web_url": "https://gitlab.com/testgroup/bots/bots-repo",
            "description": None,
            "topics": [],
            "star_count": 0,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "bots", "full_path": "testgroup/bots"},
        },
        {
            "path": "sub-bots-repo",
            "name": "sub-bots-repo",
            "http_url_to_repo": (
                "https://gitlab.com/testgroup/bots/subteam/sub-bots-repo.git"
            ),
            "ssh_url_to_repo": (
                "git@gitlab.com:testgroup/bots/subteam/sub-bots-repo.git"
            ),
            "web_url": ("https://gitlab.com/testgroup/bots/subteam/sub-bots-repo"),
            "description": None,
            "topics": [],
            "star_count": 0,
            "archived": False,
            "default_branch": "main",
            "namespace": {
                "path": "subteam",
                "full_path": "testgroup/bots/subteam",
            },
        },
    ]
    mock_urlopen([(json.dumps(response_json).encode(), {}, 200)])
    importer = GitLabImporter()
    options = ImportOptions(
        mode=ImportMode.ORG, target="testgroup", skip_groups=["bots"]
    )
    repos = list(importer.fetch_repos(options))

    # Only top-level repo should survive; bots and bots/subteam are excluded
    assert len(repos) == 1
    assert repos[0].name == "top-repo"


def test_gitlab_skip_groups_case_insensitive(
    mock_urlopen: t.Callable[..., None],
) -> None:
    """Test skip_groups matching is case-insensitive."""
    response_json: list[dict[str, t.Any]] = [
        {
            "path": "bots-repo",
            "name": "bots-repo",
            "http_url_to_repo": "https://gitlab.com/ORG/Bots/bots-repo.git",
            "ssh_url_to_repo": "git@gitlab.com:ORG/Bots/bots-repo.git",
            "web_url": "https://gitlab.com/ORG/Bots/bots-repo",
            "description": None,
            "topics": [],
            "star_count": 0,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "Bots", "full_path": "ORG/Bots"},
        },
    ]
    mock_urlopen([(json.dumps(response_json).encode(), {}, 200)])
    importer = GitLabImporter()
    # Lowercase skip group matches uppercase owner segment
    options = ImportOptions(mode=ImportMode.ORG, target="ORG", skip_groups=["bots"])
    repos = list(importer.fetch_repos(options))
    assert len(repos) == 0


def test_gitlab_with_shared_and_skip_groups_combined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that with_shared=True and skip_groups work correctly together.

    Verifies that:
    - with_shared=true is sent to the API
    - skip_groups filtering applies client-side after fetching
    - shared repos from external namespaces survive the skip filter
    - repos in skipped subgroups are excluded regardless of shared status
    """
    captured_urls: list[str] = []

    response_json: list[dict[str, t.Any]] = [
        {
            "path": "top-repo",
            "name": "top-repo",
            "http_url_to_repo": "https://gitlab.com/testgroup/top-repo.git",
            "ssh_url_to_repo": "git@gitlab.com:testgroup/top-repo.git",
            "web_url": "https://gitlab.com/testgroup/top-repo",
            "description": None,
            "topics": [],
            "star_count": 0,
            "archived": False,
            "default_branch": "main",
            # Owned directly by testgroup — passes skip filter
            "namespace": {"path": "testgroup", "full_path": "testgroup"},
        },
        {
            "path": "bots-repo",
            "name": "bots-repo",
            "http_url_to_repo": "https://gitlab.com/testgroup/bots/bots-repo.git",
            "ssh_url_to_repo": "git@gitlab.com:testgroup/bots/bots-repo.git",
            "web_url": "https://gitlab.com/testgroup/bots/bots-repo",
            "description": None,
            "topics": [],
            "star_count": 0,
            "archived": False,
            "default_branch": "main",
            # Owned by testgroup/bots — excluded by skip_groups=["bots"]
            "namespace": {"path": "bots", "full_path": "testgroup/bots"},
        },
        {
            "path": "external-repo",
            "name": "external-repo",
            "http_url_to_repo": "https://gitlab.com/external-user/external-repo.git",
            "ssh_url_to_repo": "git@gitlab.com:external-user/external-repo.git",
            "web_url": "https://gitlab.com/external-user/external-repo",
            "description": None,
            "topics": [],
            "star_count": 0,
            "archived": False,
            "default_branch": "main",
            # Shared from an external namespace — not in "bots", survives filter
            "namespace": {"path": "external-user", "full_path": "external-user"},
        },
    ]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        captured_urls.append(request.full_url)
        return MockHTTPResponse(json.dumps(response_json).encode())

    # Mock urlopen: capture URL and return all three repos
    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter()
    options = ImportOptions(
        mode=ImportMode.ORG,
        target="testgroup",
        with_shared=True,
        skip_groups=["bots"],
    )
    repos = list(importer.fetch_repos(options))

    # Assert with_shared=true was sent in the API request
    assert len(captured_urls) == 1
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(captured_urls[0]).query)
    assert qs.get("with_shared") == ["true"], (
        f"Expected with_shared=true, got: {captured_urls[0]}"
    )

    # top-repo and external-repo survive; bots-repo excluded by skip filter
    repo_names = {r.name for r in repos}
    assert repo_names == {"top-repo", "external-repo"}, (
        f"Unexpected repos returned: {repo_names}"
    )


def test_gitlab_cli_skip_groups_excludes_from_config(
    mock_urlopen: t.Callable[..., None],
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Integration: _run_import + GitLabImporter + filter_repo writes correct config.

    MockImporter.fetch_repos bypasses filter_repo, so CLI tests using it cannot
    catch regressions in the importer→filter boundary. This test uses a real
    GitLabImporter with mocked HTTP and verifies bots-repo is absent from the
    written config.
    """
    monkeypatch.setenv("HOME", str(tmp_path))

    response_json: list[dict[str, t.Any]] = [
        {
            "path": "top-repo",
            "name": "top-repo",
            "http_url_to_repo": "https://gitlab.com/testgroup/top-repo.git",
            "ssh_url_to_repo": "git@gitlab.com:testgroup/top-repo.git",
            "web_url": "https://gitlab.com/testgroup/top-repo",
            "description": None,
            "topics": [],
            "star_count": 0,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "testgroup", "full_path": "testgroup"},
        },
        {
            "path": "bots-repo",
            "name": "bots-repo",
            "http_url_to_repo": "https://gitlab.com/testgroup/bots/bots-repo.git",
            "ssh_url_to_repo": "git@gitlab.com:testgroup/bots/bots-repo.git",
            "web_url": "https://gitlab.com/testgroup/bots/bots-repo",
            "description": None,
            "topics": [],
            "star_count": 0,
            "archived": False,
            "default_branch": "main",
            "namespace": {"path": "bots", "full_path": "testgroup/bots"},
        },
    ]
    mock_urlopen([(json.dumps(response_json).encode(), {}, 200)])

    workspace = tmp_path / "repos"
    workspace.mkdir()
    config_file = tmp_path / ".vcspull.yaml"

    result = _run_import(
        GitLabImporter(),
        service_name="gitlab",
        target="testgroup",
        workspace=str(workspace),
        mode="org",
        language=None,
        topics=None,
        min_stars=0,
        include_archived=False,
        include_forks=False,
        limit=100,
        config_path_str=str(config_file),
        dry_run=False,
        yes=True,
        output_json=False,
        output_ndjson=False,
        color="never",
        skip_groups=["bots"],
    )

    assert result == 0
    assert config_file.exists()
    config = yaml.safe_load(config_file.read_text())

    all_repo_names: set[str] = set()
    for section in config.values():
        if isinstance(section, dict):
            all_repo_names.update(section.keys())

    assert "top-repo" in all_repo_names
    assert "bots-repo" not in all_repo_names


# ---------------------------------------------------------------------------
# Archived groups & subgroups (active=true + self-hosted < 18.8 fallback)
# ---------------------------------------------------------------------------


def _make_ns_project(
    name: str,
    full_path: str,
    *,
    host: str = "gitlab.com",
    archived: bool | None = False,
    marked_for_deletion_on: str | None = None,
    fork: bool = False,
) -> dict[str, object]:
    """Build a realistic GitLab project payload matching REST v4 group/search JSON."""
    path_segment = full_path.rsplit("/", 1)[-1]
    parent_id: int | None = 100 if "/" in full_path else None
    payload: dict[str, object] = {
        "id": abs(hash((full_path, name))) % 1_000_000,
        "path": name,
        "name": name,
        "path_with_namespace": f"{full_path}/{name}",
        "http_url_to_repo": f"https://{host}/{full_path}/{name}.git",
        "ssh_url_to_repo": f"git@{host}:{full_path}/{name}.git",
        "web_url": f"https://{host}/{full_path}/{name}",
        "description": None,
        "topics": [],
        "star_count": 0,
        "archived": archived,
        "marked_for_deletion_on": marked_for_deletion_on,
        "default_branch": "main",
        "namespace": {
            "id": abs(hash(full_path)) % 100_000,
            "name": path_segment,
            "path": path_segment,
            "kind": "group",
            "full_path": full_path,
            "parent_id": parent_id,
            "avatar_url": None,
            "web_url": f"https://{host}/groups/{full_path}",
        },
    }
    if fork:
        payload["forked_from_project"] = {"id": 999}
    return payload


def _make_group_payload(
    full_path: str,
    *,
    group_id: int = 10,
    archived: bool = False,
    marked_for_deletion_on: str | None = None,
) -> dict[str, object]:
    """Build a realistic GitLab group / descendant_groups item payload."""
    path_segment = full_path.rsplit("/", 1)[-1]
    return {
        "id": group_id,
        "name": path_segment,
        "path": path_segment,
        "full_path": full_path,
        "parent_id": 1 if "/" in full_path else None,
        "archived": archived,
        "marked_for_deletion_on": marked_for_deletion_on,
    }


def _http_error(url: str, code: int, body: dict[str, object]) -> urllib.error.HTTPError:
    """Construct a urllib HTTPError with JSON body."""
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs=email.message.Message(),
        fp=io.BytesIO(json.dumps(body).encode("utf-8")),
    )


class GitLabActiveParamFixture(t.NamedTuple):
    """Fixture for active/archived query parameter combinations across modes.

    Attributes
    ----------
    test_id : str
        Parametrized test identifier.
    mode : ImportMode
        GitLab import mode.
    include_archived : bool
        Whether ``--archived`` is enabled.
    expected_archived : list[str] | None
        Expected ``archived`` query parameter values, or ``None`` if omitted.
    expected_active : list[str] | None
        Expected ``active`` query parameter values, or ``None`` if omitted.
    """

    test_id: str
    mode: ImportMode
    include_archived: bool
    expected_archived: list[str] | None
    expected_active: list[str] | None


GITLAB_ACTIVE_PARAM_FIXTURES: list[GitLabActiveParamFixture] = [
    GitLabActiveParamFixture(
        test_id="org-excludes-archived-sends-active-true",
        mode=ImportMode.ORG,
        include_archived=False,
        expected_archived=["false"],
        expected_active=["true"],
    ),
    GitLabActiveParamFixture(
        test_id="org-includes-archived-omits-both",
        mode=ImportMode.ORG,
        include_archived=True,
        expected_archived=None,
        expected_active=None,
    ),
    GitLabActiveParamFixture(
        test_id="search-excludes-archived-sends-active-true",
        mode=ImportMode.SEARCH,
        include_archived=False,
        expected_archived=["false"],
        expected_active=["true"],
    ),
    GitLabActiveParamFixture(
        test_id="search-includes-archived-omits-both",
        mode=ImportMode.SEARCH,
        include_archived=True,
        expected_archived=None,
        expected_active=None,
    ),
    GitLabActiveParamFixture(
        test_id="user-excludes-archived-omits-active",
        mode=ImportMode.USER,
        include_archived=False,
        expected_archived=["false"],
        expected_active=None,
    ),
]


@pytest.mark.parametrize(
    list(GitLabActiveParamFixture._fields),
    GITLAB_ACTIVE_PARAM_FIXTURES,
    ids=[f.test_id for f in GITLAB_ACTIVE_PARAM_FIXTURES],
)
def test_gitlab_active_and_archived_query_params(
    test_id: str,
    mode: ImportMode,
    include_archived: bool,
    expected_archived: list[str] | None,
    expected_active: list[str] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify active=true and archived=false query params across modes."""
    captured_urls: list[str] = []
    response_json = [_make_ns_project("proj", "target")]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: capture request URL query string without network calls
        captured_urls.append(request.full_url)
        return MockHTTPResponse(json.dumps(response_json).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter(token="glpat-test")
    options = ImportOptions(
        mode=mode,
        target="target",
        include_archived=include_archived,
    )
    list(importer.fetch_repos(options))

    assert len(captured_urls) == 1
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(captured_urls[0]).query)
    assert qs.get("archived") == expected_archived
    assert qs.get("active") == expected_active


def test_gitlab_search_archived_null_and_deletion_scheduled_coerced(
    mock_urlopen: t.Callable[..., None],
) -> None:
    """GitLab /search ``archived: null`` -> False and deletion-scheduled -> excluded."""
    search_payload = [
        _make_ns_project("null-archived", "mygroup/sub", archived=None),
        _make_ns_project("true-archived", "mygroup/sub", archived=True),
        _make_ns_project(
            "pending-delete",
            "mygroup/sub",
            archived=False,
            marked_for_deletion_on="2026-12-20",
        ),
    ]
    mock_urlopen([(json.dumps(search_payload).encode("utf-8"), {}, 200)])

    importer = GitLabImporter(token="glpat-test")
    repos = list(
        importer.fetch_repos(
            ImportOptions(
                mode=ImportMode.SEARCH,
                target="archived",
                include_archived=False,
            )
        )
    )
    assert [r.name for r in repos] == ["null-archived"]
    assert repos[0].is_archived is False
    assert repos[0].to_dict()["is_archived"] is False


class GitLabComFastPathFixture(t.NamedTuple):
    """Fixture for gitlab.com hostname normalization and target slash stripping.

    Attributes
    ----------
    test_id : str
        Parametrized test identifier.
    base_url : str | None
        Configured GitLab base URL.
    raw_target : str
        Target group argument passed to ``ImportOptions``.
    expected_path : str
        Expected single REST endpoint path.
    """

    test_id: str
    base_url: str | None
    raw_target: str
    expected_path: str


GITLAB_COM_FAST_PATH_FIXTURES: list[GitLabComFastPathFixture] = [
    GitLabComFastPathFixture(
        test_id="default-gitlab-com",
        base_url="https://gitlab.com",
        raw_target="mygroup",
        expected_path="/api/v4/groups/mygroup/projects",
    ),
    GitLabComFastPathFixture(
        test_id="uppercase-gitlab-com-and-trailing-slash-target",
        base_url="https://GITLAB.COM/",
        raw_target="MyGroup/Sub/",
        expected_path="/api/v4/groups/MyGroup%2FSub/projects",
    ),
]


@pytest.mark.parametrize(
    list(GitLabComFastPathFixture._fields),
    GITLAB_COM_FAST_PATH_FIXTURES,
    ids=[f.test_id for f in GITLAB_COM_FAST_PATH_FIXTURES],
)
def test_gitlab_com_fast_path_single_request_with_subgroups(
    test_id: str,
    base_url: str | None,
    raw_target: str,
    expected_path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gitlab.com skips /version, /groups/{target}, and /descendant_groups."""
    captured_paths: list[str] = []
    clean_ns = raw_target.strip("/")
    projects = [
        _make_ns_project("top-repo", clean_ns),
        _make_ns_project("sub-repo", f"{clean_ns}/active-sub"),
    ]

    def urlopen_capture(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: record requested API paths to verify 1-request fast path
        captured_paths.append(urllib.parse.urlsplit(request.full_url).path)
        return MockHTTPResponse(json.dumps(projects).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", urlopen_capture)

    importer = GitLabImporter(token="glpat-test", base_url=base_url)
    repos = list(
        importer.fetch_repos(ImportOptions(mode=ImportMode.ORG, target=raw_target))
    )

    assert [r.name for r in repos] == ["top-repo", "sub-repo"]
    assert captured_paths == [expected_path]


class SelfHostedModernVersionFixture(t.NamedTuple):
    """Fixture for self-hosted GitLab >= 18.8 /version fast path.

    Attributes
    ----------
    test_id : str
        Parametrized test identifier.
    version_str : str
        Version string returned by ``GET /api/v4/version``.
    """

    test_id: str
    version_str: str


SELF_HOSTED_MODERN_VERSION_FIXTURES: list[SelfHostedModernVersionFixture] = [
    SelfHostedModernVersionFixture(test_id="18.8.0-ce", version_str="18.8.0"),
    SelfHostedModernVersionFixture(test_id="18.8.0-ee", version_str="18.8.0-ee"),
    SelfHostedModernVersionFixture(test_id="19.7.0-pre", version_str="19.7.0-pre"),
]


@pytest.mark.parametrize(
    list(SelfHostedModernVersionFixture._fields),
    SELF_HOSTED_MODERN_VERSION_FIXTURES,
    ids=[f.test_id for f in SELF_HOSTED_MODERN_VERSION_FIXTURES],
)
def test_gitlab_self_hosted_modern_version_fast_path_and_caching(
    test_id: str,
    version_str: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Self-hosted GitLab >= 18.8 probes /version once and skips group fallbacks."""
    host = "gitlab.archlinux.org"
    captured_paths: list[str] = []
    projects = [
        _make_ns_project("pacman", "archlinux", host=host),
        _make_ns_project("pkg", "archlinux/packaging", host=host),
    ]

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: route self-hosted /projects and /version requests
        path = urllib.parse.urlsplit(request.full_url).path
        captured_paths.append(path)
        if path == "/api/v4/groups/archlinux/projects":
            return MockHTTPResponse(json.dumps(projects).encode("utf-8"))
        if path == "/api/v4/version":
            return MockHTTPResponse(
                json.dumps({"version": version_str, "revision": "deadbeef"}).encode(
                    "utf-8"
                )
            )
        pytest.fail(f"Unexpected HTTP request on modern GitLab: {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    importer = GitLabImporter(token="glpat-arch", base_url=f"https://{host}")
    first_repos = list(
        importer.fetch_repos(ImportOptions(mode=ImportMode.ORG, target="archlinux"))
    )
    second_repos = list(
        importer.fetch_repos(ImportOptions(mode=ImportMode.ORG, target="archlinux"))
    )

    assert [r.name for r in first_repos] == ["pacman", "pkg"]
    assert [r.name for r in second_repos] == ["pacman", "pkg"]
    assert captured_paths == [
        "/api/v4/groups/archlinux/projects",
        "/api/v4/version",
        "/api/v4/groups/archlinux/projects",
    ]


def test_gitlab_self_hosted_skips_version_probe_when_no_candidate_repos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Self-hosted importer makes 0 extra calls when filter_repo leaves 0 candidates."""
    host = "gitlab.example.org"
    captured_paths: list[str] = []
    projects = [_make_ns_project("fork-only", "mygroup/sub", host=host, fork=True)]

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: fail if /version or group endpoints are called
        path = urllib.parse.urlsplit(request.full_url).path
        captured_paths.append(path)
        if path == "/api/v4/groups/mygroup/projects":
            return MockHTTPResponse(json.dumps(projects).encode("utf-8"))
        pytest.fail(f"Unexpected HTTP request: {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    importer = GitLabImporter(token="glpat-self", base_url=f"https://{host}")
    repos = list(
        importer.fetch_repos(
            ImportOptions(mode=ImportMode.ORG, target="mygroup", include_forks=False)
        )
    )
    assert repos == []
    assert captured_paths == ["/api/v4/groups/mygroup/projects"]


def test_gitlab_self_hosted_include_archived_skips_all_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Self-hosted --archived skips /version and group fallback endpoints."""
    host = "gitlab.example.org"
    captured_paths: list[str] = []
    projects = [
        _make_ns_project(
            "archived-proj", "mygroup/archived-sub", host=host, archived=True
        )
    ]

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: ensure --archived only requests /projects
        path = urllib.parse.urlsplit(request.full_url).path
        captured_paths.append(path)
        if path == "/api/v4/groups/mygroup/projects":
            return MockHTTPResponse(json.dumps(projects).encode("utf-8"))
        pytest.fail(f"Unexpected HTTP request with --archived: {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    importer = GitLabImporter(token="glpat-self", base_url=f"https://{host}")
    repos = list(
        importer.fetch_repos(
            ImportOptions(mode=ImportMode.ORG, target="mygroup", include_archived=True)
        )
    )
    assert [r.name for r in repos] == ["archived-proj"]
    assert captured_paths == ["/api/v4/groups/mygroup/projects"]


class SelfHostedLegacyVersionFixture(t.NamedTuple):
    """Fixture for GitLab < 18.8 group/descendant_groups fallback.

    Attributes
    ----------
    test_id : str
        Parametrized test identifier.
    version_str : str
        Legacy GitLab version string.
    limit : int
        Configured ``--limit`` (including ``sys.maxsize`` for ``--limit 0``).
    """

    test_id: str
    version_str: str
    limit: int


SELF_HOSTED_LEGACY_VERSION_FIXTURES: list[SelfHostedLegacyVersionFixture] = [
    SelfHostedLegacyVersionFixture(
        test_id="18.7.2-default-limit",
        version_str="18.7.2",
        limit=20,
    ),
    SelfHostedLegacyVersionFixture(
        test_id="17.11.4-ee-unlimited-no-false-warning",
        version_str="17.11.4-ee",
        limit=sys.maxsize,
    ),
]


@pytest.mark.parametrize(
    list(SelfHostedLegacyVersionFixture._fields),
    SELF_HOSTED_LEGACY_VERSION_FIXTURES,
    ids=[f.test_id for f in SELF_HOSTED_LEGACY_VERSION_FIXTURES],
)
def test_gitlab_self_hosted_legacy_fallback_filters_archived_and_deleting_subgroups(
    test_id: str,
    version_str: str,
    limit: int,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """GitLab < 18.8 excludes inactive subgroups without false truncation warnings."""
    host = "gitlab.example.org"
    captured_paths: list[str] = []
    projects = [
        _make_ns_project("root-repo", "mygroup", host=host),
        _make_ns_project("active-sub-repo", "mygroup/active-sub", host=host),
        _make_ns_project("archived-sub-repo", "mygroup/archived-sub", host=host),
        # Nested sub-subgroup whose own archived flag is False while parent is archived
        _make_ns_project(
            "nested-leaf-repo", "mygroup/archived-sub/nested-leaf", host=host
        ),
        _make_ns_project("deleting-sub-repo", "mygroup/pending-delete", host=host),
        # Sibling subgroup sharing string prefix without slash boundary must survive
        _make_ns_project(
            "similar-prefix-repo", "mygroup/archived-sub-active", host=host
        ),
    ]
    descendant_groups_page_1 = [
        _make_group_payload("mygroup/active-sub", group_id=10, archived=False),
        _make_group_payload("mygroup/archived-sub", group_id=11, archived=True),
        _make_group_payload(
            "mygroup/archived-sub/nested-leaf", group_id=12, archived=False
        ),
    ]
    descendant_groups_page_2 = [
        _make_group_payload(
            "mygroup/pending-delete",
            group_id=13,
            archived=False,
            marked_for_deletion_on="2026-12-20",
        ),
        _make_group_payload("mygroup/archived-sub-active", group_id=14, archived=False),
    ]

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: simulate GitLab < 18.8 ignoring active=true on /projects
        parsed = urllib.parse.urlsplit(request.full_url)
        qs = urllib.parse.parse_qs(parsed.query)
        captured_paths.append(parsed.path)
        if parsed.path == "/api/v4/groups/mygroup/projects":
            return MockHTTPResponse(
                json.dumps(projects).encode("utf-8"),
                {"x-total": "6"},
                200,
            )
        if parsed.path == "/api/v4/version":
            return MockHTTPResponse(
                json.dumps({"version": version_str}).encode("utf-8")
            )
        if parsed.path == "/api/v4/groups/mygroup":
            return MockHTTPResponse(
                json.dumps(
                    _make_group_payload("mygroup", group_id=1, archived=False)
                ).encode("utf-8")
            )
        if parsed.path == "/api/v4/groups/mygroup/descendant_groups":
            page = qs.get("page", ["1"])[0]
            if page == "1":
                return MockHTTPResponse(
                    json.dumps(descendant_groups_page_1).encode("utf-8"),
                    {"x-next-page": "2"},
                    200,
                )
            return MockHTTPResponse(
                json.dumps(descendant_groups_page_2).encode("utf-8"),
                {"x-next-page": ""},
                200,
            )
        pytest.fail(f"Unexpected HTTP request: {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    importer = GitLabImporter(token="glpat-legacy", base_url=f"https://{host}")
    with caplog.at_level(logging.WARNING, logger="vcspull._internal.remotes.gitlab"):
        repos = list(
            importer.fetch_repos(
                ImportOptions(mode=ImportMode.ORG, target="mygroup", limit=limit)
            )
        )

    assert [r.name for r in repos] == [
        "root-repo",
        "active-sub-repo",
        "similar-prefix-repo",
    ]
    assert captured_paths == [
        "/api/v4/groups/mygroup/projects",
        "/api/v4/version",
        "/api/v4/groups/mygroup",
        "/api/v4/groups/mygroup/descendant_groups",
        "/api/v4/groups/mygroup/descendant_groups",
    ]
    # All pages were consumed without hitting --limit; no bogus "--limit 0" warning
    assert [r.getMessage() for r in caplog.records] == []


def test_gitlab_self_hosted_legacy_limit_advances_to_page_two_and_reuses_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When page 1 filters archived subgroups below --limit, page 2 reuses caches."""
    host = "gitlab.example.org"
    captured_paths: list[str] = []
    # Page 1 has 100 repos (99 in archived-sub + 1 active); --limit 2 needs page 2
    page_1_projects = [
        _make_ns_project(f"arch-{idx}", "mygroup/archived-sub", host=host)
        for idx in range(99)
    ] + [_make_ns_project("active-1", "mygroup/active-sub", host=host)]
    page_2_projects = [
        _make_ns_project("active-2", "mygroup/active-sub", host=host),
        _make_ns_project("active-3", "mygroup/active-sub", host=host),
    ]
    descendants = [
        _make_group_payload("mygroup/archived-sub", group_id=10, archived=True),
        _make_group_payload("mygroup/active-sub", group_id=11, archived=False),
    ]

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: 2-page project listing on < 18.8 with 99 archived on page 1
        parsed = urllib.parse.urlsplit(request.full_url)
        qs = urllib.parse.parse_qs(parsed.query)
        captured_paths.append(parsed.path)
        if parsed.path == "/api/v4/groups/mygroup/projects":
            page = qs.get("page", ["1"])[0]
            if page == "1":
                return MockHTTPResponse(
                    json.dumps(page_1_projects).encode("utf-8"),
                    {"x-total": "102", "x-next-page": "2"},
                    200,
                )
            return MockHTTPResponse(
                json.dumps(page_2_projects).encode("utf-8"),
                {"x-total": "102", "x-next-page": ""},
                200,
            )
        if parsed.path == "/api/v4/version":
            return MockHTTPResponse(json.dumps({"version": "18.6.1"}).encode("utf-8"))
        if parsed.path == "/api/v4/groups/mygroup":
            return MockHTTPResponse(
                json.dumps(_make_group_payload("mygroup", group_id=1)).encode("utf-8")
            )
        if parsed.path == "/api/v4/groups/mygroup/descendant_groups":
            return MockHTTPResponse(json.dumps(descendants).encode("utf-8"))
        pytest.fail(f"Unexpected HTTP request: {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    importer = GitLabImporter(token="glpat-legacy", base_url=f"https://{host}")
    repos = list(
        importer.fetch_repos(
            ImportOptions(mode=ImportMode.ORG, target="mygroup", limit=2)
        )
    )

    assert [r.name for r in repos] == ["active-1", "active-2"]
    assert captured_paths == [
        "/api/v4/groups/mygroup/projects",
        "/api/v4/version",
        "/api/v4/groups/mygroup",
        "/api/v4/groups/mygroup/descendant_groups",
        "/api/v4/groups/mygroup/projects",
    ]


def test_gitlab_self_hosted_legacy_descendant_groups_over_100_and_stuck_next_page_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """descendant_groups paginates >100 subgroups and guards stuck x-next-page."""
    host = "gitlab.example.org"
    descendant_pages_requested: list[str] = []
    projects = [
        _make_ns_project("keep-repo", "mygroup/sub-050", host=host),
        _make_ns_project("drop-repo-p2", "mygroup/sub-105", host=host),
    ]
    page_1_groups = [
        _make_group_payload(f"mygroup/sub-{idx:03d}", group_id=idx, archived=False)
        for idx in range(100)
    ]
    page_2_groups = [
        _make_group_payload("mygroup/sub-105", group_id=105, archived=True),
    ]

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: 100 active subgroups on page 1 + archived subgroup on page 2
        # with a buggy stuck x-next-page="2" header to prove loop termination
        parsed = urllib.parse.urlsplit(request.full_url)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/v4/groups/mygroup/projects":
            return MockHTTPResponse(json.dumps(projects).encode("utf-8"))
        if parsed.path == "/api/v4/version":
            return MockHTTPResponse(json.dumps({"version": "18.7.0"}).encode("utf-8"))
        if parsed.path == "/api/v4/groups/mygroup":
            return MockHTTPResponse(
                json.dumps(_make_group_payload("mygroup", group_id=1)).encode("utf-8")
            )
        if parsed.path == "/api/v4/groups/mygroup/descendant_groups":
            page = qs.get("page", ["1"])[0]
            descendant_pages_requested.append(page)
            if page == "1":
                # Omit x-next-page on page 1 so len(data) == 100 triggers page 2
                return MockHTTPResponse(json.dumps(page_1_groups).encode("utf-8"))
            # Return stuck x-next-page="2" on page 2; next_page <= page must break
            return MockHTTPResponse(
                json.dumps(page_2_groups).encode("utf-8"),
                {"x-next-page": "2"},
                200,
            )
        pytest.fail(f"Unexpected HTTP request: {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    importer = GitLabImporter(token="glpat-legacy", base_url=f"https://{host}")
    repos = list(
        importer.fetch_repos(ImportOptions(mode=ImportMode.ORG, target="mygroup"))
    )

    assert [r.name for r in repos] == ["keep-repo"]
    assert descendant_pages_requested == ["1", "2"]


def test_gitlab_self_hosted_legacy_skips_descendant_groups_without_subgroup_repos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GitLab < 18.8 skips /descendant_groups when all candidate repos are top-level."""
    host = "gitlab.example.org"
    captured_paths: list[str] = []
    projects = [_make_ns_project("root-only", "mygroup", host=host)]

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: verify /descendant_groups is never called for root-only group
        path = urllib.parse.urlsplit(request.full_url).path
        captured_paths.append(path)
        if path == "/api/v4/groups/mygroup/projects":
            return MockHTTPResponse(json.dumps(projects).encode("utf-8"))
        if path == "/api/v4/version":
            return MockHTTPResponse(json.dumps({"version": "18.7.2"}).encode("utf-8"))
        if path == "/api/v4/groups/mygroup":
            return MockHTTPResponse(
                json.dumps(_make_group_payload("mygroup", group_id=1)).encode("utf-8")
            )
        pytest.fail(f"Unexpected HTTP request: {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    importer = GitLabImporter(token="glpat-legacy", base_url=f"https://{host}")
    repos = list(
        importer.fetch_repos(ImportOptions(mode=ImportMode.ORG, target="mygroup"))
    )

    assert [r.name for r in repos] == ["root-only"]
    assert captured_paths == [
        "/api/v4/groups/mygroup/projects",
        "/api/v4/version",
        "/api/v4/groups/mygroup",
    ]


class DirectInactiveTargetFixture(t.NamedTuple):
    """Fixture for directly targeting an inactive group or child of inactive ancestor.

    Attributes
    ----------
    test_id : str
        Parametrized test identifier.
    target : str
        Group target passed to ``ImportOptions``.
    group_responses : dict[str, dict[str, object] | int]
        Mapping of group API path to JSON payload or HTTP status error code.
    expected_paths : list[str]
        Exact sequence of HTTP paths expected before early return.
    """

    test_id: str
    target: str
    group_responses: dict[str, dict[str, object] | int]
    expected_paths: list[str]


DIRECT_INACTIVE_TARGET_FIXTURES: list[DirectInactiveTargetFixture] = [
    DirectInactiveTargetFixture(
        test_id="direct-archived-subgroup-resolves-in-one-group-call",
        target="mygroup/old-sub",
        group_responses={
            "/api/v4/groups/mygroup%2Fold-sub": _make_group_payload(
                "mygroup/old-sub", archived=True
            ),
            # Ancestor returns 403 to subgroup-only member; deepest-first never hits it
            "/api/v4/groups/mygroup": 403,
        },
        expected_paths=[
            "/api/v4/groups/mygroup%2Fold-sub/projects",
            "/api/v4/version",
            "/api/v4/groups/mygroup%2Fold-sub",
        ],
    ),
    DirectInactiveTargetFixture(
        test_id="direct-deletion-scheduled-subgroup",
        target="mygroup/old-sub",
        group_responses={
            "/api/v4/groups/mygroup%2Fold-sub": _make_group_payload(
                "mygroup/old-sub",
                archived=False,
                marked_for_deletion_on="2026-12-20",
            ),
        },
        expected_paths=[
            "/api/v4/groups/mygroup%2Fold-sub/projects",
            "/api/v4/version",
            "/api/v4/groups/mygroup%2Fold-sub",
        ],
    ),
    DirectInactiveTargetFixture(
        test_id="unarchived-child-under-archived-ancestor-walks-upward",
        target="archived-parent/unarchived-child",
        group_responses={
            "/api/v4/groups/archived-parent%2Funarchived-child": _make_group_payload(
                "archived-parent/unarchived-child", archived=False
            ),
            "/api/v4/groups/archived-parent": _make_group_payload(
                "archived-parent", archived=True
            ),
        },
        expected_paths=[
            "/api/v4/groups/archived-parent%2Funarchived-child/projects",
            "/api/v4/version",
            "/api/v4/groups/archived-parent%2Funarchived-child",
            "/api/v4/groups/archived-parent",
        ],
    ),
]


@pytest.mark.parametrize(
    list(DirectInactiveTargetFixture._fields),
    DIRECT_INACTIVE_TARGET_FIXTURES,
    ids=[f.test_id for f in DIRECT_INACTIVE_TARGET_FIXTURES],
)
def test_gitlab_self_hosted_legacy_direct_inactive_target_yields_zero_repos(
    test_id: str,
    target: str,
    group_responses: dict[str, dict[str, object] | int],
    expected_paths: list[str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Directly targeting an inactive group or ancestor on < 18.8 yields 0 repos."""
    host = "gitlab.example.org"
    captured_paths: list[str] = []
    encoded_target = urllib.parse.quote(target, safe="")
    projects = [
        _make_ns_project("sub-repo-1", target, host=host),
        _make_ns_project("sub-repo-2", target, host=host),
    ]

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: return x-total=10 & x-next-page=2 to verify immediate return
        # with zero false truncation warnings
        path = urllib.parse.urlsplit(request.full_url).path
        captured_paths.append(path)
        if path == f"/api/v4/groups/{encoded_target}/projects":
            return MockHTTPResponse(
                json.dumps(projects).encode("utf-8"),
                {"x-total": "10", "x-next-page": "2"},
                200,
            )
        if path == "/api/v4/version":
            return MockHTTPResponse(json.dumps({"version": "17.11.0"}).encode("utf-8"))
        if path in group_responses:
            outcome = group_responses[path]
            if isinstance(outcome, int):
                raise _http_error(request.full_url, outcome, {"message": "Forbidden"})
            return MockHTTPResponse(json.dumps(outcome).encode("utf-8"))
        pytest.fail(f"Unexpected HTTP request: {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    importer = GitLabImporter(token="glpat-legacy", base_url=f"https://{host}")
    with caplog.at_level(logging.WARNING, logger="vcspull._internal.remotes.gitlab"):
        repos = list(
            importer.fetch_repos(ImportOptions(mode=ImportMode.ORG, target=target))
        )

    assert repos == []
    assert captured_paths == expected_paths
    assert [r.getMessage() for r in caplog.records] == []


class SelfHostedVersionFallbackFixture(t.NamedTuple):
    """Fixture for unauthenticated or failing /version fallback scenarios.

    Attributes
    ----------
    test_id : str
        Parametrized test identifier.
    token : str | None
        API token passed to ``GitLabImporter``.
    version_outcome : str
        ``"skip"`` (unauthenticated), ``"401"``, or ``"non-dict"``.
    expect_version_call : bool
        Whether ``GET /version`` is expected to be attempted.
    """

    test_id: str
    token: str | None
    version_outcome: str
    expect_version_call: bool


SELF_HOSTED_VERSION_FALLBACK_FIXTURES: list[SelfHostedVersionFallbackFixture] = [
    SelfHostedVersionFallbackFixture(
        test_id="unauthenticated-skips-version-endpoint",
        token=None,
        version_outcome="skip",
        expect_version_call=False,
    ),
    SelfHostedVersionFallbackFixture(
        test_id="authenticated-401-on-version-falls-back",
        token="glpat-limited",
        version_outcome="401",
        expect_version_call=True,
    ),
    SelfHostedVersionFallbackFixture(
        test_id="authenticated-non-dict-version-falls-back",
        token="glpat-weird",
        version_outcome="non-dict",
        expect_version_call=True,
    ),
]


@pytest.mark.parametrize(
    list(SelfHostedVersionFallbackFixture._fields),
    SELF_HOSTED_VERSION_FALLBACK_FIXTURES,
    ids=[f.test_id for f in SELF_HOSTED_VERSION_FALLBACK_FIXTURES],
)
def test_gitlab_self_hosted_unauthenticated_and_error_version_fallback(
    test_id: str,
    token: str | None,
    version_outcome: str,
    expect_version_call: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unauthenticated or failed /version probes fall back to group inspection."""
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    monkeypatch.delenv("GL_TOKEN", raising=False)

    host = "gitlab.example.org"
    captured_paths: list[str] = []
    projects = [
        _make_ns_project("keep-repo", "mygroup/active", host=host),
        _make_ns_project("drop-repo", "mygroup/archived", host=host),
    ]
    descendants = [
        _make_group_payload("mygroup/active", group_id=10, archived=False),
        _make_group_payload("mygroup/archived", group_id=11, archived=True),
    ]

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: exercise unauthenticated and erroring /version paths
        path = urllib.parse.urlsplit(request.full_url).path
        captured_paths.append(path)
        if path == "/api/v4/groups/mygroup/projects":
            return MockHTTPResponse(json.dumps(projects).encode("utf-8"))
        if path == "/api/v4/version":
            if version_outcome == "401":
                raise _http_error(
                    request.full_url, 401, {"message": "401 Unauthorized"}
                )
            if version_outcome == "non-dict":
                return MockHTTPResponse(b'["unexpected"]')
            pytest.fail("Unauthenticated importer must not call /version")
        if path == "/api/v4/groups/mygroup":
            return MockHTTPResponse(
                json.dumps(_make_group_payload("mygroup", group_id=1)).encode("utf-8")
            )
        if path == "/api/v4/groups/mygroup/descendant_groups":
            return MockHTTPResponse(json.dumps(descendants).encode("utf-8"))
        pytest.fail(f"Unexpected HTTP request: {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    importer = GitLabImporter(token=token, base_url=f"https://{host}")
    repos = list(
        importer.fetch_repos(ImportOptions(mode=ImportMode.ORG, target="mygroup"))
    )

    assert [r.name for r in repos] == ["keep-repo"]
    assert ("/api/v4/version" in captured_paths) is expect_version_call


class FallbackDegradationFixture(t.NamedTuple):
    """Fixture for graceful degradation when group or descendant endpoints fail.

    Attributes
    ----------
    test_id : str
        Parametrized test identifier.
    group_outcome : str
        ``"ok"``, ``"403"``, ``"404"``, or ``"non-dict"``.
    descendants_outcome : str
        ``"403"``, ``"non-list"``, or ``"page2-500"``.
    expected_repos : list[str]
        Repositories expected to survive graceful fallback.
    expect_debug_log : bool
        Whether a ``DEBUG`` breadcrumb is logged under the GitLab importer logger.
    """

    test_id: str
    group_outcome: str
    descendants_outcome: str
    expected_repos: list[str]
    expect_debug_log: bool


FALLBACK_DEGRADATION_FIXTURES: list[FallbackDegradationFixture] = [
    FallbackDegradationFixture(
        test_id="group-403-and-descendants-403",
        group_outcome="403",
        descendants_outcome="403",
        expected_repos=["keep-sub-repo", "arch-p1-repo"],
        expect_debug_log=True,
    ),
    FallbackDegradationFixture(
        test_id="group-404-and-descendants-non-list",
        group_outcome="404",
        descendants_outcome="non-list",
        expected_repos=["keep-sub-repo", "arch-p1-repo"],
        expect_debug_log=True,
    ),
    FallbackDegradationFixture(
        test_id="group-non-dict-and-descendants-page2-500-keeps-page1-prefixes",
        group_outcome="non-dict",
        descendants_outcome="page2-500",
        expected_repos=["keep-sub-repo"],
        expect_debug_log=True,
    ),
]


@pytest.mark.parametrize(
    list(FallbackDegradationFixture._fields),
    FALLBACK_DEGRADATION_FIXTURES,
    ids=[f.test_id for f in FALLBACK_DEGRADATION_FIXTURES],
)
def test_gitlab_self_hosted_group_and_descendant_errors_degrade_gracefully(
    test_id: str,
    group_outcome: str,
    descendants_outcome: str,
    expected_repos: list[str],
    expect_debug_log: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Errors or malformed payloads on fallback endpoints degrade without aborting."""
    host = "gitlab.example.org"
    projects = [
        _make_ns_project("keep-sub-repo", "mygroup/active-sub", host=host),
        _make_ns_project("arch-p1-repo", "mygroup/archived-p1", host=host),
    ]

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: inject 403/404/500 and malformed JSON on fallback endpoints
        parsed = urllib.parse.urlsplit(request.full_url)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/v4/groups/mygroup/projects":
            return MockHTTPResponse(json.dumps(projects).encode("utf-8"))
        if parsed.path == "/api/v4/version":
            return MockHTTPResponse(json.dumps({"version": "18.7.0"}).encode("utf-8"))
        if parsed.path == "/api/v4/groups/mygroup":
            if group_outcome == "403":
                raise _http_error(request.full_url, 403, {"message": "403 Forbidden"})
            if group_outcome == "404":
                raise _http_error(request.full_url, 404, {"message": "404 Not Found"})
            if group_outcome == "non-dict":
                return MockHTTPResponse(b'["not-a-dict"]')
            return MockHTTPResponse(
                json.dumps(_make_group_payload("mygroup", group_id=1)).encode("utf-8")
            )
        if parsed.path == "/api/v4/groups/mygroup/descendant_groups":
            if descendants_outcome == "403":
                raise _http_error(request.full_url, 403, {"message": "403 Forbidden"})
            if descendants_outcome == "non-list":
                return MockHTTPResponse(b'{"unexpected": true}')
            page = qs.get("page", ["1"])[0]
            if page == "1":
                return MockHTTPResponse(
                    json.dumps(
                        [_make_group_payload("mygroup/archived-p1", archived=True)]
                    ).encode("utf-8"),
                    {"x-next-page": "2"},
                    200,
                )
            raise _http_error(request.full_url, 500, {"message": "500 Internal Error"})
        pytest.fail(f"Unexpected HTTP request: {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    importer = GitLabImporter(token="glpat-legacy", base_url=f"https://{host}")
    with caplog.at_level(logging.DEBUG, logger="vcspull._internal.remotes.gitlab"):
        repos = list(
            importer.fetch_repos(ImportOptions(mode=ImportMode.ORG, target="mygroup"))
        )

    assert [r.name for r in repos] == expected_repos
    debug_records = [r for r in caplog.records if r.levelno == logging.DEBUG]
    assert bool(debug_records) is expect_debug_log


def test_gitlab_cli_sync_prunes_archived_subgroup_and_removes_empty_section(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """GitLab < 18.8 --sync prunes an archived subgroup and drops its section."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    host = "gitlab.example.org"
    workspace = tmp_path / "repos"
    workspace.mkdir()
    config_file = tmp_path / ".vcspull.yaml"

    save_config_yaml(
        config_file,
        {
            "~/repos/": {
                "top-repo": {
                    "repo": f"git+git@{host}:mygroup/top-repo.git",
                    "metadata": {"imported_from": "gitlab:mygroup"},
                },
            },
            "~/repos/archived-sub/": {
                "sub-repo": {
                    "repo": f"git+git@{host}:mygroup/archived-sub/sub-repo.git",
                    "metadata": {"imported_from": "gitlab:mygroup"},
                },
            },
            "~/preexisting-empty/": {},
        },
    )

    projects = [
        _make_ns_project("top-repo", "mygroup", host=host),
        _make_ns_project("sub-repo", "mygroup/archived-sub", host=host),
    ]
    descendants = [_make_group_payload("mygroup/archived-sub", archived=True)]

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: GitLab 18.7 returns archived-sub project, filtered by fallback
        path = urllib.parse.urlsplit(request.full_url).path
        if path == "/api/v4/groups/mygroup/projects":
            return MockHTTPResponse(json.dumps(projects).encode("utf-8"))
        if path == "/api/v4/version":
            return MockHTTPResponse(json.dumps({"version": "18.7.2"}).encode("utf-8"))
        if path == "/api/v4/groups/mygroup":
            return MockHTTPResponse(
                json.dumps(_make_group_payload("mygroup", group_id=1)).encode("utf-8")
            )
        if path == "/api/v4/groups/mygroup/descendant_groups":
            return MockHTTPResponse(json.dumps(descendants).encode("utf-8"))
        pytest.fail(f"Unexpected HTTP request: {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    result = _run_import(
        GitLabImporter(token="glpat-legacy", base_url=f"https://{host}"),
        service_name="gitlab",
        target="mygroup",
        workspace=str(workspace),
        mode="org",
        language=None,
        topics=None,
        min_stars=0,
        include_archived=False,
        include_forks=False,
        limit=100,
        config_path_str=str(config_file),
        dry_run=False,
        yes=True,
        output_json=False,
        output_ndjson=False,
        color="never",
        sync=True,
        import_source="gitlab:mygroup",
    )

    assert result == 0
    written = ConfigReader.from_file(config_file).content
    assert "top-repo" in written["~/repos/"]
    assert "~/repos/archived-sub/" not in written
    assert written["~/preexisting-empty/"] == {}


class GitLabDirectTargetSyncFixture(t.NamedTuple):
    """Fixture for 0-repo --sync on direct GitLab group targets.

    Attributes
    ----------
    test_id : str
        Parametrized test identifier.
    base_url : str | None
        GitLab base URL (``None`` for ``gitlab.com``).
    token : str | None
        GitLab API token (``None`` for unauthenticated).
    target : str
        Targeted group path.
    projects_on_api : list[dict[str, object]]
        Projects returned by ``GET /groups/{target}/projects``.
    group_payloads : dict[str, dict[str, object]]
        Payloads returned by ``GET /groups/{prefix}``.
    expect_pruned : bool
        Whether the stale ``imported_from`` entry should be pruned and its
        emptied section removed.
    """

    test_id: str
    base_url: str | None
    token: str | None
    target: str
    projects_on_api: list[dict[str, object]]
    group_payloads: dict[str, dict[str, object]]
    expect_pruned: bool


GITLAB_DIRECT_TARGET_SYNC_FIXTURES: list[GitLabDirectTargetSyncFixture] = [
    GitLabDirectTargetSyncFixture(
        test_id="gitlab-com-direct-archived-subgroup-prunes-and-drops-section",
        base_url=None,
        token="glpat-test",
        target="mygroup/archived-sub",
        projects_on_api=[],
        group_payloads={
            "/api/v4/groups/mygroup%2Farchived-sub": _make_group_payload(
                "mygroup/archived-sub", archived=True
            ),
        },
        expect_pruned=True,
    ),
    GitLabDirectTargetSyncFixture(
        test_id="self-hosted-legacy-archived-ancestor-prunes-and-reuses-cache",
        base_url="https://gitlab.example.org",
        token="glpat-legacy",
        target="archived-parent/unarchived-child",
        projects_on_api=[
            _make_ns_project(
                "sub-repo",
                "archived-parent/unarchived-child",
                host="gitlab.example.org",
            )
        ],
        group_payloads={
            "/api/v4/groups/archived-parent%2Funarchived-child": _make_group_payload(
                "archived-parent/unarchived-child", archived=False
            ),
            "/api/v4/groups/archived-parent": _make_group_payload(
                "archived-parent", archived=True
            ),
        },
        expect_pruned=True,
    ),
    GitLabDirectTargetSyncFixture(
        test_id="unauthenticated-public-active-group-with-private-repos-never-prunes",
        base_url=None,
        token=None,
        target="mygroup/public-sub",
        projects_on_api=[],
        group_payloads={
            "/api/v4/groups/mygroup%2Fpublic-sub": _make_group_payload(
                "mygroup/public-sub", archived=False
            ),
            "/api/v4/groups/mygroup": _make_group_payload("mygroup", archived=False),
        },
        expect_pruned=False,
    ),
]


@pytest.mark.parametrize(
    list(GitLabDirectTargetSyncFixture._fields),
    GITLAB_DIRECT_TARGET_SYNC_FIXTURES,
    ids=[f.test_id for f in GITLAB_DIRECT_TARGET_SYNC_FIXTURES],
)
def test_gitlab_cli_sync_direct_target_reconciles_only_confirmed_inactive_groups(
    test_id: str,
    base_url: str | None,
    token: str | None,
    target: str,
    projects_on_api: list[dict[str, object]],
    group_payloads: dict[str, dict[str, object]],
    expect_pruned: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Direct 0-repo --sync prunes inactive targets while keeping active ones."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    monkeypatch.delenv("GL_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)

    workspace = tmp_path / "repos" / "sub"
    workspace.mkdir(parents=True)
    config_file = tmp_path / ".vcspull.yaml"
    initial: dict[str, object] = {
        "~/repos/sub/": {
            "sub-repo": {
                "repo": f"git+git@gitlab.com:{target}/sub-repo.git",
                "metadata": {"imported_from": f"gitlab:{target}"},
            },
        },
    }
    save_config_yaml(config_file, initial)

    encoded_target = urllib.parse.quote(target, safe="")
    group_call_counts: dict[str, int] = {}

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: serve projects, /version (for self-hosted), and /groups/{prefix}
        path = urllib.parse.urlsplit(request.full_url).path
        if path == f"/api/v4/groups/{encoded_target}/projects":
            return MockHTTPResponse(json.dumps(projects_on_api).encode("utf-8"))
        if path == "/api/v4/version":
            return MockHTTPResponse(json.dumps({"version": "18.7.0"}).encode("utf-8"))
        if path in group_payloads:
            group_call_counts[path] = group_call_counts.get(path, 0) + 1
            return MockHTTPResponse(json.dumps(group_payloads[path]).encode("utf-8"))
        pytest.fail(f"Unexpected HTTP request: {request.full_url}")

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    result = _run_import(
        GitLabImporter(token=token, base_url=base_url),
        service_name="gitlab",
        target=target,
        workspace=str(workspace),
        mode="org",
        language=None,
        topics=None,
        min_stars=0,
        include_archived=False,
        include_forks=False,
        limit=100,
        config_path_str=str(config_file),
        dry_run=False,
        yes=True,
        output_json=False,
        output_ndjson=False,
        color="never",
        sync=True,
        import_source=f"gitlab:{target}",
    )

    assert result == 0
    written = ConfigReader.from_file(config_file).content
    if expect_pruned:
        assert written == {}
        # _checked_targets prevents duplicate /groups/{prefix} calls across fetch + sync
        assert all(count == 1 for count in group_call_counts.values())
    else:
        assert written == initial


def test_handle_gitlab_normalizes_trailing_slash_and_case_mismatched_subgroup_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """handle_gitlab strips trailing slash on target and preserves subgroup casing."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    workspace = tmp_path / "repos"
    workspace.mkdir()
    config_file = tmp_path / ".vcspull.yaml"
    projects = [_make_ns_project("api-svc", "mygroup/Platform")]

    def urlopen_router(
        request: urllib.request.Request,
        timeout: int | None = None,
    ) -> MockHTTPResponse:
        # Mock urlopen: return lowercase group root with mixed-case subgroup
        path = urllib.parse.urlsplit(request.full_url).path
        assert path == "/api/v4/groups/MyGroup/projects"
        return MockHTTPResponse(json.dumps(projects).encode("utf-8"))

    monkeypatch.setattr("urllib.request.urlopen", urlopen_router)

    args = argparse.Namespace(
        target="MyGroup/",
        workspace=str(workspace),
        mode="org",
        token="glpat-test",
        base_url=None,
        language=None,
        topics=None,
        min_stars=0,
        include_archived=False,
        include_forks=False,
        limit=100,
        config=str(config_file),
        dry_run=False,
        yes=True,
        output_json=False,
        output_ndjson=False,
        color="never",
        use_https=False,
        flatten_groups=False,
        with_shared=False,
        skip_groups=None,
        sync=True,
        prune=False,
        prune_untracked=False,
        no_project=False,
        trust_project=False,
    )

    assert handle_gitlab(args) == 0
    written = ConfigReader.from_file(config_file).content
    assert "~/repos/Platform/" in written
    entry = written["~/repos/Platform/"]["api-svc"]
    assert entry["metadata"]["imported_from"] == "gitlab:MyGroup"
