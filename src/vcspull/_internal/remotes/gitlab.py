"""GitLab repository importer for vcspull."""

from __future__ import annotations

import collections.abc
import contextlib
import logging
import re
import typing as t
import urllib.parse

from .base import (
    AuthenticationError,
    HTTPClient,
    ImportMode,
    ImportOptions,
    RemoteImportError,
    RemoteRepo,
    filter_repo,
    get_token_from_env,
)

log = logging.getLogger(__name__)

GITLAB_API_URL = "https://gitlab.com"
DEFAULT_PER_PAGE = 100
_GITLAB_VERSION_RE = re.compile(r"^(\d+)\.(\d+)(?:[.\-+~]|\Z)")


def _parse_gitlab_version(version: object) -> tuple[int, int] | None:
    """Parse ``(major, minor)`` from a GitLab ``/version`` string.

    Returns ``None`` when *version* does not start with ``"<major>.<minor>"``.

    Examples
    --------
    >>> _parse_gitlab_version("18.8.0-ee")
    (18, 8)
    >>> _parse_gitlab_version("19.7.0-pre")
    (19, 7)
    >>> _parse_gitlab_version("17.11.4")
    (17, 11)
    >>> _parse_gitlab_version(None) is None
    True
    >>> _parse_gitlab_version("invalid") is None
    True
    """
    if not isinstance(version, str):
        return None
    match = _GITLAB_VERSION_RE.match(version.strip())
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def _is_group_payload_inactive(group: object) -> bool:
    """Return ``True`` when a GitLab group payload is archived or pending deletion.

    Examples
    --------
    >>> _is_group_payload_inactive({"archived": True, "marked_for_deletion_on": None})
    True
    >>> _is_group_payload_inactive(
    ...     {"archived": False, "marked_for_deletion_on": "2026-12-20"}
    ... )
    True
    >>> _is_group_payload_inactive({"archived": False, "marked_for_deletion_on": None})
    False
    >>> _is_group_payload_inactive({"archived": False, "marked_for_deletion_on": ""})
    False
    >>> _is_group_payload_inactive("not-a-dict")
    False
    """
    if not isinstance(group, dict):
        return False
    return group.get("archived") is True or bool(group.get("marked_for_deletion_on"))


def _is_under_inactive_subgroup(
    owner_lower: str,
    inactive_prefixes: collections.abc.Set[str],
) -> bool:
    """Return ``True`` when *owner_lower* equals or nests under an inactive prefix.

    Examples
    --------
    >>> prefixes = {"org/archived-sub"}
    >>> _is_under_inactive_subgroup("org/archived-sub", prefixes)
    True
    >>> _is_under_inactive_subgroup("org/archived-sub/deep", prefixes)
    True
    >>> _is_under_inactive_subgroup("org/archived-sub-2", prefixes)
    False
    >>> _is_under_inactive_subgroup("org/active", prefixes)
    False
    >>> _is_under_inactive_subgroup("", prefixes)
    False
    """
    if not inactive_prefixes:
        return False
    normalized = owner_lower.strip("/")
    if not normalized:
        return False
    parts = normalized.split("/")
    return any(
        "/".join(parts[:idx]) in inactive_prefixes for idx in range(1, len(parts) + 1)
    )


class GitLabImporter:
    """Importer for GitLab repositories.

    Supports three modes:
    - USER: Fetch repositories for a user
    - ORG: Fetch repositories for a group (organization)
    - SEARCH: Search for repositories (requires authentication)

    Examples
    --------
    >>> importer = GitLabImporter()
    >>> importer.service_name
    'GitLab'
    """

    service_name: str = "GitLab"

    def __init__(
        self,
        token: str | None = None,
        base_url: str | None = None,
    ) -> None:
        """Initialize the GitLab importer.

        Parameters
        ----------
        token : str | None
            GitLab API token. If not provided, will try GITLAB_TOKEN env var.
        base_url : str | None
            Base URL for self-hosted GitLab instances. Defaults to gitlab.com.

        Notes
        -----
        Set ``GITLAB_TOKEN`` or ``GL_TOKEN`` for authentication. A token with
        the ``read_api`` scope is the minimum for listing projects. Search mode
        **requires** authentication.

        Create a token at
        https://gitlab.com/-/user_settings/personal_access_tokens.

        Examples
        --------
        >>> importer = GitLabImporter(token="fake")
        >>> importer.service_name
        'GitLab'
        """
        self._token = token or get_token_from_env("GITLAB_TOKEN", "GL_TOKEN")
        self._base_url = (base_url or GITLAB_API_URL).rstrip("/")
        hostname = urllib.parse.urlsplit(self._base_url).hostname
        is_gitlab_com = (hostname or "").lower() == "gitlab.com"
        self._supports_active_param: bool | None = True if is_gitlab_com else None
        self._checked_targets: dict[str, bool] = {}
        self._client = HTTPClient(
            f"{self._base_url}/api/v4",
            token=self._token,
            auth_header="PRIVATE-TOKEN",
            auth_prefix="",  # GitLab uses token directly without prefix
            user_agent="vcspull",
        )

    @property
    def is_authenticated(self) -> bool:
        """Check if the importer has authentication configured.

        Returns
        -------
        bool
            True if a token is configured

        Examples
        --------
        >>> GitLabImporter(token="fake").is_authenticated
        True
        """
        return self._token is not None

    def _supports_active_filter(self) -> bool:
        """Return whether the server honors ``active=true`` on project listings.

        ``gitlab.com`` runs GitLab >= 18.8 and needs no probe. Self-hosted
        instances are probed once via ``GET /version`` when authenticated and
        cached on ``self._supports_active_param``.

        Examples
        --------
        >>> GitLabImporter()._supports_active_filter()
        True
        """
        if self._supports_active_param is not None:
            return self._supports_active_param
        if not self.is_authenticated:
            # GET /version requires authentication on GitLab; skip the 401 round-trip.
            self._supports_active_param = False
            return False
        try:
            data, headers = self._client.get(
                "/version",
                service_name=self.service_name,
            )
            self._log_rate_limit(headers)
        except RemoteImportError:
            log.debug(
                "gitlab version probe failed, using group fallback",
                exc_info=True,
            )
            self._supports_active_param = False
            return False
        if not isinstance(data, dict):
            self._supports_active_param = False
            return False
        parsed = _parse_gitlab_version(data.get("version"))
        self._supports_active_param = parsed is not None and parsed >= (18, 8)
        return self._supports_active_param

    def _is_target_group_inactive(self, raw_target: str) -> bool:
        """Check whether *raw_target* or any ancestor group is inactive.

        Walks slash-delimited group prefixes from deepest to shallowest via
        ``GET /groups/{prefix}`` so subgroup-only members resolve leaf status
        in one request while still catching archived or deletion-scheduled
        ancestors on GitLab < 18.8.

        Examples
        --------
        >>> importer = GitLabImporter(token="fake")
        >>> with getfixture("monkeypatch").context() as m:
        ...     m.setattr(
        ...         importer._client,
        ...         "get",
        ...         lambda endpoint, **kw: (
        ...             {"archived": True, "marked_for_deletion_on": None},
        ...             {},
        ...         ),
        ...     )
        ...     importer._is_target_group_inactive("org/archived-sub")
        True
        """
        clean_target = raw_target.strip("/")
        if not clean_target:
            return False
        cache_key = clean_target.lower()
        if cache_key in self._checked_targets:
            return self._checked_targets[cache_key]

        segments = [seg for seg in clean_target.split("/") if seg]
        prefixes = ["/".join(segments[:idx]) for idx in range(len(segments), 0, -1)]
        for prefix in prefixes:
            prefix_key = prefix.lower()
            cached = self._checked_targets.get(prefix_key)
            if cached is True:
                self._checked_targets[cache_key] = True
                return True
            if cached is False:
                continue
            encoded_prefix = urllib.parse.quote(prefix, safe="")
            try:
                data, headers = self._client.get(
                    f"/groups/{encoded_prefix}",
                    service_name=self.service_name,
                )
                self._log_rate_limit(headers)
            except RemoteImportError:
                log.debug(
                    "gitlab group status check failed for %s",
                    prefix,
                    exc_info=True,
                )
                continue
            if _is_group_payload_inactive(data):
                self._checked_targets[prefix_key] = True
                self._checked_targets[cache_key] = True
                return True

        self._checked_targets[cache_key] = False
        return False

    def is_target_inactive(self, options: ImportOptions) -> bool:
        """Return ``True`` when *options* targets a confirmed inactive group.

        Only group imports excluding archived repositories qualify; user and
        search modes always return ``False``.

        Examples
        --------
        >>> importer = GitLabImporter(token="fake")
        >>> importer.is_target_inactive(
        ...     ImportOptions(mode=ImportMode.USER, target="alice")
        ... )
        False
        >>> with getfixture("monkeypatch").context() as m:
        ...     m.setattr(
        ...         importer._client,
        ...         "get",
        ...         lambda endpoint, **kw: (
        ...             {"archived": True, "marked_for_deletion_on": None},
        ...             {},
        ...         ),
        ...     )
        ...     importer.is_target_inactive(
        ...         ImportOptions(mode=ImportMode.ORG, target="org/old")
        ...     )
        True
        """
        if options.mode != ImportMode.ORG or options.include_archived:
            return False
        return self._is_target_group_inactive(options.target)

    def _fetch_inactive_subgroup_prefixes(self, encoded_target: str) -> set[str]:
        """Collect lowercase ``full_path`` prefixes of inactive descendant groups.

        Paginates ``GET /groups/{target}/descendant_groups`` and returns any
        prefixes gathered before an error or non-list payload.

        Examples
        --------
        >>> importer = GitLabImporter(token="fake")
        >>> with getfixture("monkeypatch").context() as m:
        ...     m.setattr(
        ...         importer._client,
        ...         "get",
        ...         lambda endpoint, **kw: (
        ...             [
        ...                 {"full_path": "Org/Old", "archived": True},
        ...                 {"full_path": "Org/Active", "archived": False},
        ...             ],
        ...             {},
        ...         ),
        ...     )
        ...     importer._fetch_inactive_subgroup_prefixes("Org")
        {'org/old'}
        """
        prefixes: set[str] = set()
        page = 1
        while True:
            try:
                data, headers = self._client.get(
                    f"/groups/{encoded_target}/descendant_groups",
                    params={"per_page": DEFAULT_PER_PAGE, "page": page},
                    service_name=self.service_name,
                )
                self._log_rate_limit(headers)
            except RemoteImportError:
                log.debug(
                    "gitlab descendant_groups fallback failed for %s on page %d",
                    encoded_target,
                    page,
                    exc_info=True,
                )
                break
            if not isinstance(data, list) or not data:
                break
            for item in data:
                if isinstance(item, dict) and _is_group_payload_inactive(item):
                    full_path = item.get("full_path")
                    if isinstance(full_path, str):
                        normalized = full_path.strip("/").lower()
                        if normalized:
                            prefixes.add(normalized)
            if "x-next-page" in headers:
                raw_next = headers["x-next-page"].strip()
                if not raw_next:
                    break
                try:
                    next_page = int(raw_next)
                except ValueError:
                    break
                if next_page <= page:
                    break
                page = next_page
            elif len(data) < DEFAULT_PER_PAGE:
                break
            else:
                page += 1
        return prefixes

    def fetch_repos(self, options: ImportOptions) -> t.Iterator[RemoteRepo]:
        """Fetch repositories from GitLab.

        Parameters
        ----------
        options : ImportOptions
            Import options

        Yields
        ------
        RemoteRepo
            Repository information

        Raises
        ------
        AuthenticationError
            When authentication fails or is required for search
        RateLimitError
            When rate limit is exceeded
        NotFoundError
            When user/group is not found
        """
        self._checked_targets.clear()
        if options.mode == ImportMode.USER:
            yield from self._fetch_user(options)
        elif options.mode == ImportMode.ORG:
            yield from self._fetch_group(options)
        elif options.mode == ImportMode.SEARCH:
            yield from self._fetch_search(options)

    def _fetch_user(self, options: ImportOptions) -> t.Iterator[RemoteRepo]:
        """Fetch repositories for a user.

        Parameters
        ----------
        options : ImportOptions
            Import options

        Yields
        ------
        RemoteRepo
            Repository information
        """
        target = urllib.parse.quote(options.target.strip("/"), safe="")
        endpoint = f"/users/{target}/projects"
        yield from self._paginate_repos(endpoint, options)

    def _fetch_group(self, options: ImportOptions) -> t.Iterator[RemoteRepo]:
        """Fetch repositories for a group (organization).

        Parameters
        ----------
        options : ImportOptions
            Import options

        Yields
        ------
        RemoteRepo
            Repository information
        """
        # URL-encode the group name (handles slashes in subgroups, etc.)
        target = urllib.parse.quote(options.target.strip("/"), safe="")
        endpoint = f"/groups/{target}/projects"
        yield from self._paginate_repos(
            endpoint,
            options,
            include_subgroups=True,
            encoded_group=target,
        )

    def _fetch_search(self, options: ImportOptions) -> t.Iterator[RemoteRepo]:
        """Search for repositories.

        Note: GitLab search API requires authentication.

        Parameters
        ----------
        options : ImportOptions
            Import options

        Yields
        ------
        RemoteRepo
            Repository information

        Raises
        ------
        AuthenticationError
            When not authenticated (GitLab search requires auth)
        """
        if not self.is_authenticated:
            msg = (
                "GitLab search API requires authentication. Please provide "
                "a token via --token or GITLAB_TOKEN environment variable."
            )
            raise AuthenticationError(msg, service=self.service_name)

        endpoint = "/search"
        page = 1
        count = 0
        total_available: int | None = None
        last_x_next_page: str | None = None

        while count < options.limit:
            # Always use DEFAULT_PER_PAGE to maintain consistent pagination offset.
            # Changing per_page between pages causes offset misalignment and duplicates.
            params: dict[str, str | int] = {
                "scope": "projects",
                "search": options.target,
                "per_page": DEFAULT_PER_PAGE,
                "page": page,
            }

            if not options.include_archived:
                params["archived"] = "false"
                params["active"] = "true"

            data, headers = self._client.get(
                endpoint,
                params=params,
                service_name=self.service_name,
            )

            self._log_rate_limit(headers)

            # Capture x-total from first response
            if page == 1:
                x_total = headers.get("x-total")
                if x_total is not None:
                    with contextlib.suppress(ValueError, TypeError):
                        total_available = int(x_total)

            last_x_next_page = headers.get("x-next-page") or None

            if not isinstance(data, list) or not data:
                break

            for item in data:
                if count >= options.limit:
                    break

                repo = self._parse_repo(item)
                if filter_repo(repo, options):
                    yield repo
                    count += 1

            # Check if there are more pages
            if len(data) < DEFAULT_PER_PAGE:
                break

            page += 1

        # Warn if results were truncated by --limit
        self._warn_truncation(
            count,
            options.limit,
            total_available,
            last_x_next_page,
            has_client_filters=bool(
                options.skip_groups
                or options.language
                or options.topics
                or options.min_stars > 0
            ),
        )

    def _paginate_repos(
        self,
        endpoint: str,
        options: ImportOptions,
        *,
        include_subgroups: bool = False,
        encoded_group: str | None = None,
    ) -> t.Iterator[RemoteRepo]:
        """Paginate through project listing endpoints.

        Parameters
        ----------
        endpoint : str
            API endpoint
        options : ImportOptions
            Import options
        include_subgroups : bool
            Whether to include projects from subgroups
        encoded_group : str | None
            URL-encoded group target path when ``include_subgroups`` is True.

        Yields
        ------
        RemoteRepo
            Repository information
        """
        page = 1
        count = 0
        total_available: int | None = None
        last_x_next_page: str | None = None
        group_key = encoded_group or urllib.parse.quote(
            options.target.strip("/"), safe=""
        )
        target_lower = options.target.strip("/").lower()
        subgroup_prefix = f"{target_lower}/"
        target_checked = False
        descendants_checked = False
        inactive_subgroups: set[str] = set()

        while count < options.limit:
            # Always use DEFAULT_PER_PAGE to maintain consistent pagination offset.
            # Changing per_page between pages causes offset misalignment and duplicates.
            params: dict[str, str | int] = {
                "per_page": DEFAULT_PER_PAGE,
                "page": page,
                "order_by": "last_activity_at",
                "sort": "desc",
            }

            if include_subgroups:
                params["include_subgroups"] = "true"
                params["with_shared"] = "true" if options.with_shared else "false"

            if not options.include_archived:
                params["archived"] = "false"
                # GitLab >= 18.8 filters inactive ancestor groups via active=true.
                if include_subgroups:
                    params["active"] = "true"
            # When include_archived=True, omit the param to get all projects

            data, headers = self._client.get(
                endpoint,
                params=params,
                service_name=self.service_name,
            )

            self._log_rate_limit(headers)

            # Capture x-total from first response
            if page == 1:
                x_total = headers.get("x-total")
                if x_total is not None:
                    with contextlib.suppress(ValueError, TypeError):
                        total_available = int(x_total)

            last_x_next_page = headers.get("x-next-page") or None

            if not isinstance(data, list) or not data:
                break

            for item in data:
                if count >= options.limit:
                    break

                repo = self._parse_repo(item)
                if not filter_repo(repo, options):
                    continue

                if (
                    include_subgroups
                    and not options.include_archived
                    and not self._supports_active_filter()
                ):
                    if not target_checked:
                        target_checked = True
                        if self._is_target_group_inactive(options.target):
                            return
                    owner_lower = repo.owner.strip("/").lower()
                    if owner_lower.startswith(subgroup_prefix):
                        if not descendants_checked:
                            descendants_checked = True
                            inactive_subgroups = self._fetch_inactive_subgroup_prefixes(
                                group_key
                            )
                        if _is_under_inactive_subgroup(owner_lower, inactive_subgroups):
                            continue

                yield repo
                count += 1

            # Check if there are more pages
            if len(data) < DEFAULT_PER_PAGE:
                break

            page += 1

        # Warn if results were truncated by --limit
        self._warn_truncation(
            count,
            options.limit,
            total_available,
            last_x_next_page,
            has_client_filters=bool(
                options.skip_groups
                or options.language
                or options.topics
                or options.min_stars > 0
            ),
        )

    def _warn_truncation(
        self,
        count: int,
        limit: int,
        total_available: int | None,
        x_next_page: str | None,
        *,
        has_client_filters: bool = False,
    ) -> None:
        """Warn if results were truncated by the --limit option.

        Parameters
        ----------
        count : int
            Number of repositories returned after client-side filtering
        limit : int
            The configured limit
        total_available : int | None
            Value of x-total header (None if absent). Reflects the unfiltered
            server-side total; may overstate the count of repos matching
            client-side filters (skip_groups, language, topics).
        x_next_page : str | None
            Value of x-next-page header (None if absent/empty)
        has_client_filters : bool
            True when any client-side filter (skip_groups, language, topics,
            min_stars) is active; suppresses the early ``count < limit`` return
            so the qualified warning can fire even when count < limit.
        """
        # Without client-side filters, count < limit means we consumed all
        # server results without hitting the limit — no truncation to warn about.
        # With active filters, skip the early return: count < limit may simply
        # reflect that filters excluded repos, while total_available still
        # exceeds count and is worth surfacing to the user.
        if count < limit and not has_client_filters:
            return

        if total_available is not None and total_available > count:
            if has_client_filters:
                log.warning(
                    "Showing %d repositories; %d total on server "
                    "(note: server total includes projects excluded by "
                    "--skip-group / --language / --topics / --min-stars; "
                    "use --limit 0 to fetch all matching your filters)",
                    count,
                    total_available,
                )
            else:
                log.warning(
                    "Showing %d of %d repositories (use --limit 0 to fetch all)",
                    count,
                    total_available,
                )
        elif x_next_page is not None:
            log.warning(
                "Showing %d repositories; more are available "
                "(use --limit 0 to fetch all)",
                count,
            )

    def _log_rate_limit(self, headers: dict[str, str]) -> None:
        """Log rate limit information from response headers.

        Parameters
        ----------
        headers : dict[str, str]
            Response headers (lowercase keys)
        """
        remaining = headers.get("ratelimit-remaining")
        limit = headers.get("ratelimit-limit")

        if remaining is not None and limit is not None:
            try:
                remaining_int = int(remaining)
            except (ValueError, TypeError):
                return
            if remaining_int < 10:
                log.warning(
                    "GitLab API rate limit low: %s/%s remaining",
                    remaining,
                    limit,
                )
            else:
                log.debug(
                    "GitLab API rate limit: %s/%s remaining",
                    remaining,
                    limit,
                )

    def _parse_repo(self, data: dict[str, t.Any]) -> RemoteRepo:
        """Parse GitLab API response into RemoteRepo.

        Parameters
        ----------
        data : dict
            GitLab API project data

        Returns
        -------
        RemoteRepo
            Parsed repository information

        Examples
        --------
        >>> importer = GitLabImporter()
        >>> importer._parse_repo({"path": "app", "archived": None}).is_archived
        False
        >>> importer._parse_repo(
        ...     {
        ...         "path": "app",
        ...         "archived": False,
        ...         "marked_for_deletion_on": "2026-12-20",
        ...     }
        ... ).is_archived
        True
        """
        # Use 'path' instead of 'name' for filesystem-safe name
        name = data.get("path", data.get("name", ""))

        # Prefer the full namespace path for subgroup-aware import behavior.
        namespace = data.get("namespace") or {}
        owner = namespace.get("full_path")
        if not owner:
            path_with_namespace = data.get("path_with_namespace")
            if isinstance(path_with_namespace, str) and "/" in path_with_namespace:
                owner = path_with_namespace.rsplit("/", 1)[0]
            else:
                owner = namespace.get("path", namespace.get("name", ""))

        # Check if it's a fork
        is_fork = data.get("forked_from_project") is not None
        is_archived = bool(
            data.get("archived")
            or data.get("marked_for_deletion_on")
            or data.get("marked_for_deletion_at")
        )

        return RemoteRepo(
            name=name,
            clone_url=data.get("http_url_to_repo", ""),
            ssh_url=data.get("ssh_url_to_repo", ""),
            html_url=data.get("web_url", ""),
            description=data.get("description"),
            language=None,  # GitLab doesn't return language in list endpoints
            topics=tuple(data.get("topics") or data.get("tag_list") or []),
            stars=data.get("star_count", 0),
            is_fork=is_fork,
            is_archived=is_archived,
            default_branch=data.get("default_branch", "main"),
            owner=owner,
        )
