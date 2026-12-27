"""Central output style formatting for vcspull repository entries."""

from __future__ import annotations

import collections.abc
import logging
import pathlib
import subprocess
import typing as t

from vcspull.exc import UnknownHomeError, VCSPullError
from vcspull.types import (
    ConfigStyle,
    RawRepoEntry,
    RemoteURLsDict,
    YamlValue,
)
from vcspull.util import expand_user

log = logging.getLogger(__name__)

RemoteEntry: t.TypeAlias = str | RemoteURLsDict | collections.abc.Mapping[str, str]
_FieldValueT = t.TypeVar("_FieldValueT")
_SectionValueT = t.TypeVar("_SectionValueT")


def _infer_vcs_from_url(url: str) -> str | None:
    """Extract the VCS type from a prefixed URL.

    Parameters
    ----------
    url : str
        Repository URL, optionally prefixed (e.g. ``"git+https://..."``).

    Returns
    -------
    str | None
        ``"git"``, ``"hg"``, ``"svn"``, or ``None`` when no prefix is found.

    Examples
    --------
    >>> _infer_vcs_from_url("git+https://github.com/user/repo.git")
    'git'
    >>> _infer_vcs_from_url("hg+https://hg.example.com/repo")
    'hg'
    >>> _infer_vcs_from_url("https://github.com/user/repo.git") is None
    True
    """
    for prefix in ("git+", "hg+", "svn+"):
        if url.startswith(prefix):
            return prefix[:-1]
    return None


def _strip_vcs_prefix(url: str) -> str:
    """Remove a VCS prefix from a URL.

    Parameters
    ----------
    url : str
        Repository URL, optionally prefixed (e.g. ``"git+https://..."``).

    Returns
    -------
    str
        URL without VCS prefix.

    Examples
    --------
    >>> _strip_vcs_prefix("git+https://github.com/user/repo.git")
    'https://github.com/user/repo.git'
    >>> _strip_vcs_prefix("https://github.com/user/repo.git")
    'https://github.com/user/repo.git'
    """
    for prefix in ("git+", "hg+", "svn+"):
        if url.startswith(prefix):
            return url[len(prefix) :]
    return url


def _read_git_remotes(repo_path: pathlib.Path) -> dict[str, str] | None:
    """Read git remote names and URLs from a local repository.

    Parameters
    ----------
    repo_path : pathlib.Path
        Path to a git working tree.

    Returns
    -------
    dict[str, str] | None
        Mapping of remote name to fetch URL, or ``None`` on failure.

    Examples
    --------
    >>> import pathlib
    >>> _read_git_remotes(pathlib.Path("/nonexistent")) is None
    True
    """
    # Require a .git entry so git -C never walks up to an enclosing checkout.
    if not (repo_path / ".git").exists():
        return None

    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), "remote", "-v"],
            check=True,
            capture_output=True,
            text=True,
            errors="replace",
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None

    remotes: dict[str, str] = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and line.endswith("(fetch)"):
            remotes[parts[0]] = parts[1]
    return remotes or None


def _extract_url(
    repo_data: str | collections.abc.Mapping[str, _FieldValueT],
) -> str:
    """Get the URL from any entry form.

    Parameters
    ----------
    repo_data : str | Mapping[str, _FieldValueT]
        Repository entry in any style.

    Returns
    -------
    str
        The repository URL.

    Examples
    --------
    >>> _extract_url("git+https://github.com/user/repo.git")
    'git+https://github.com/user/repo.git'
    >>> _extract_url({"repo": "git+https://github.com/user/repo.git"})
    'git+https://github.com/user/repo.git'
    """
    if isinstance(repo_data, str):
        return repo_data
    raw_url = repo_data.get("url") or repo_data.get("repo", "")
    return raw_url if isinstance(raw_url, str) else str(raw_url)


def _is_redundant_vcs(vcs_value: _FieldValueT, url: str) -> bool:
    """Return whether ``vcs`` is already encoded in *url*'s prefix.

    Examples
    --------
    >>> _is_redundant_vcs("git", "git+https://github.com/u/r.git")
    True
    >>> _is_redundant_vcs("svn", "svn://svn.example.com/repo")
    False
    """
    if vcs_value is None:
        return True
    if not isinstance(vcs_value, str):
        return False
    inferred = _infer_vcs_from_url(url)
    return inferred is not None and vcs_value == inferred


def _is_redundant_remotes(remotes_value: _FieldValueT, url: str) -> bool:
    """Return whether ``remotes`` only repeats *url* under ``origin``.

    Examples
    --------
    >>> _is_redundant_remotes(
    ...     {"origin": "https://github.com/u/r.git"},
    ...     "git+https://github.com/u/r.git",
    ... )
    True
    >>> _is_redundant_remotes(
    ...     {
    ...         "origin": "https://github.com/u/r.git",
    ...         "upstream": "https://github.com/up/r.git",
    ...     },
    ...     "git+https://github.com/u/r.git",
    ... )
    False
    """
    if not isinstance(remotes_value, collections.abc.Mapping):
        return False
    if set(remotes_value.keys()) != {"origin"}:
        return False
    bare_url = _strip_vcs_prefix(url)
    origin = remotes_value["origin"]
    if isinstance(origin, str):
        return origin == bare_url
    if isinstance(origin, collections.abc.Mapping):
        fetch_url = origin.get("fetch_url")
        push_url = origin.get("push_url")
        return (
            set(origin.keys()) == {"fetch_url", "push_url"}
            and isinstance(fetch_url, str)
            and isinstance(push_url, str)
            and fetch_url == bare_url
            and push_url == bare_url
        )
    return False


def _strip_redundant_style_keys(
    repo_data: collections.abc.Mapping[str, _FieldValueT],
) -> dict[str, str | _FieldValueT]:
    """Normalize ``url`` to ``repo`` and drop redundant ``vcs``/``remotes``.

    Examples
    --------
    >>> _strip_redundant_style_keys(
    ...     {
    ...         "repo": "git+https://github.com/u/r.git",
    ...         "vcs": "git",
    ...         "remotes": {"origin": "https://github.com/u/r.git"},
    ...     }
    ... )
    {'repo': 'git+https://github.com/u/r.git'}
    """
    url = _extract_url(repo_data)
    stripped: dict[str, str | _FieldValueT] = {}
    for key, value in repo_data.items():
        if key == "url":
            if "repo" not in repo_data:
                stripped["repo"] = value
            elif repo_data["repo"] != value:
                stripped["url"] = value
            continue
        if key == "vcs" and _is_redundant_vcs(value, url):
            continue
        if key == "remotes" and _is_redundant_remotes(value, url):
            continue
        stripped[key] = value
    return stripped


def _has_extra_keys(
    repo_data: str | collections.abc.Mapping[str, _FieldValueT],
) -> bool:
    """Check whether an entry carries configuration beyond ``repo`` / ``url``.

    Redundant ``vcs`` and single-``origin`` ``remotes`` values that repeat the
    primary URL do not count as extra keys.

    Parameters
    ----------
    repo_data : str | Mapping[str, _FieldValueT]
        Repository entry.

    Returns
    -------
    bool
        ``True`` when collapsing to a bare URL would discard configuration.

    Examples
    --------
    >>> _has_extra_keys("git+https://github.com/user/repo.git")
    False
    >>> _has_extra_keys({"repo": "url"})
    False
    >>> _has_extra_keys({"repo": "url", "shell_command_after": "make"})
    True
    """
    if isinstance(repo_data, str):
        return False
    stripped = _strip_redundant_style_keys(repo_data)
    return bool(set(stripped.keys()) - {"repo"})


def format_repo_entry(
    url: str,
    *,
    style: ConfigStyle,
    vcs: str | None = None,
    existing_remotes: collections.abc.Mapping[str, RemoteEntry] | None = None,
    repo_path: pathlib.Path | None = None,
) -> RawRepoEntry:
    """Create a single repository config entry in the requested style.

    Parameters
    ----------
    url : str
        The full repository URL (e.g. ``"git+https://..."``).
    style : ConfigStyle
        Desired output style.
    vcs : str | None
        Explicit VCS backend when ``url`` carries no ``<vcs>+`` prefix.
    existing_remotes : Mapping[str, RemoteEntry] | None
        Pre-fetched remote mapping; skips ``git remote -v`` when provided.
    repo_path : pathlib.Path | None
        Local clone path, used to read remotes for :attr:`ConfigStyle.VERBOSE`.

    Returns
    -------
    str | dict
        ``str`` for concise, ``dict`` for standard / verbose.

    Examples
    --------
    >>> from vcspull.types import ConfigStyle
    >>> format_repo_entry("git+https://github.com/u/r.git", style=ConfigStyle.CONCISE)
    'git+https://github.com/u/r.git'
    >>> entry = format_repo_entry(
    ...     "git+https://github.com/u/r.git", style=ConfigStyle.STANDARD
    ... )
    >>> entry == {"repo": "git+https://github.com/u/r.git"}
    True
    """
    if style is ConfigStyle.CONCISE:
        return url

    if style is ConfigStyle.STANDARD:
        return {"repo": url}

    entry: dict[str, YamlValue] = {"repo": url}

    effective_vcs = vcs or _infer_vcs_from_url(url)
    if effective_vcs is not None:
        entry["vcs"] = effective_vcs

    # libvcs rejects remotes on Subversion projects.
    if effective_vcs == "svn":
        return entry

    remotes: dict[str, str | dict[str, str]] | None = (
        {
            name: (
                {str(k): str(v) for k, v in remote_val.items()}
                if isinstance(remote_val, collections.abc.Mapping)
                else remote_val
            )
            for name, remote_val in existing_remotes.items()
        }
        if existing_remotes is not None
        else None
    )
    if remotes is None and repo_path is not None and effective_vcs in (None, "git"):
        disk = _read_git_remotes(repo_path)
        if disk is not None:
            remotes = dict(disk)
    if remotes is None:
        remotes = {"origin": _strip_vcs_prefix(url)}

    entry["remotes"] = remotes
    return entry


def restyle_repo_entry(
    repo_name: str,
    repo_data: str | collections.abc.Mapping[str, _FieldValueT],
    *,
    style: ConfigStyle,
    repo_path: pathlib.Path | None = None,
) -> tuple[str | dict[str, YamlValue | _FieldValueT], list[str]]:
    """Convert an existing entry to a different style.

    Parameters
    ----------
    repo_name : str
        Name of the repository (for warning messages).
    repo_data : str | Mapping[str, _FieldValueT]
        Current entry value.
    style : ConfigStyle
        Target output style.
    repo_path : pathlib.Path | None
        Local clone path, used for verbose remote reading.

    Returns
    -------
    tuple[str | dict, list[str]]
        The restyled entry and a list of warning messages (may be empty).

    Examples
    --------
    >>> from vcspull.types import ConfigStyle
    >>> entry, warns = restyle_repo_entry(
    ...     "myrepo", {"repo": "git+https://github.com/u/r.git"},
    ...     style=ConfigStyle.CONCISE,
    ... )
    >>> entry
    'git+https://github.com/u/r.git'
    >>> warns
    []
    >>> restyle_repo_entry(
    ...     "docs",
    ...     {"url": "git+https://github.com/u/r.git", "alias": "u-docs"},
    ...     style=ConfigStyle.CONCISE,
    ... )
    ({'repo': 'git+https://github.com/u/r.git', 'alias': 'u-docs'}, [])
    """
    warnings: list[str] = []
    url = _extract_url(repo_data)

    if style is ConfigStyle.CONCISE:
        if isinstance(repo_data, collections.abc.Mapping):
            stripped_concise = _strip_redundant_style_keys(repo_data)
            if {"repo"} < set(stripped_concise) <= {"repo", "alias", "groups", "if"}:
                return dict(stripped_concise), warnings
        if _has_extra_keys(repo_data):
            warnings.append(
                f"'{repo_name}' has extra keys that would be lost in concise "
                f"style; keeping original entry"
            )
            if isinstance(repo_data, str):
                return repo_data, warnings
            return dict(repo_data), warnings
        return url, warnings

    if style is ConfigStyle.STANDARD:
        if isinstance(repo_data, collections.abc.Mapping):
            stripped: dict[str, YamlValue | _FieldValueT] = dict(
                _strip_redundant_style_keys(repo_data)
            )
            return stripped, warnings
        return {"repo": url}, warnings

    declared_vcs: str | None = None
    if isinstance(repo_data, collections.abc.Mapping):
        raw_vcs = repo_data.get("vcs")
        if isinstance(raw_vcs, str):
            declared_vcs = raw_vcs
    effective_vcs = declared_vcs or _infer_vcs_from_url(url)

    existing_remotes: dict[str, RemoteEntry] | None = None
    if isinstance(repo_data, collections.abc.Mapping) and "remotes" in repo_data:
        raw_remotes = repo_data["remotes"]
        if (
            isinstance(raw_remotes, collections.abc.Mapping)
            and raw_remotes
            and not _is_redundant_remotes(raw_remotes, url)
        ):
            parsed_remotes: dict[str, RemoteEntry] = {}
            for k, v in raw_remotes.items():
                if not isinstance(k, str):
                    continue
                if isinstance(v, str):
                    parsed_remotes[k] = v
                elif isinstance(v, collections.abc.Mapping):
                    parsed_remotes[k] = {str(rk): str(rv) for rk, rv in v.items()}
            existing_remotes = parsed_remotes or None
            if (
                existing_remotes is not None
                and repo_path is not None
                and effective_vcs in (None, "git")
            ):
                disk_remotes = _read_git_remotes(repo_path)
                if disk_remotes:
                    existing_remotes = {**disk_remotes, **existing_remotes}

    formatted_entry = format_repo_entry(
        url,
        style=ConfigStyle.VERBOSE,
        vcs=declared_vcs,
        existing_remotes=existing_remotes,
        repo_path=repo_path,
    )
    assert isinstance(formatted_entry, dict)
    verbose_entry: dict[str, YamlValue | _FieldValueT] = dict(formatted_entry)

    if isinstance(repo_data, collections.abc.Mapping):
        for key, value in repo_data.items():
            if key == "remotes" and verbose_entry.get("vcs") == "svn":
                continue
            if key not in verbose_entry and (
                key != "url" or ("repo" in repo_data and repo_data["repo"] != value)
            ):
                verbose_entry[key] = value

    return verbose_entry, warnings


def apply_config_style(
    config_data: collections.abc.Mapping[
        str,
        collections.abc.Mapping[str, str | collections.abc.Mapping[str, _FieldValueT]]
        | _SectionValueT,
    ],
    *,
    style: ConfigStyle,
    base_dirs: collections.abc.Mapping[str, pathlib.Path] | None = None,
) -> tuple[
    dict[str, dict[str, str | dict[str, YamlValue | _FieldValueT]] | _SectionValueT],
    int,
    list[str],
]:
    """Restyle all entries in a full config dict.

    Parameters
    ----------
    config_data : Mapping
        Full vcspull configuration mapping.
    style : ConfigStyle
        Target output style.
    base_dirs : Mapping[str, pathlib.Path] | None
        Optional mapping of workspace labels to resolved filesystem paths,
        used to locate repo clones for verbose remote reading.

    Returns
    -------
    tuple[dict, int, list[str]]
        The restyled configuration, count of changed entries, and warnings.

    Examples
    --------
    >>> from vcspull.types import ConfigStyle
    >>> cfg = {"~/code/": {"flask": "git+https://github.com/pallets/flask.git"}}
    >>> styled, count, warns = apply_config_style(cfg, style=ConfigStyle.STANDARD)
    >>> styled["~/code/"]["flask"]
    {'repo': 'git+https://github.com/pallets/flask.git'}
    >>> count
    1
    """
    result: dict[
        str, dict[str, str | dict[str, YamlValue | _FieldValueT]] | _SectionValueT
    ] = {}
    change_count = 0
    all_warnings: list[str] = []

    for workspace_label, repos in config_data.items():
        if not isinstance(repos, collections.abc.Mapping):
            result[workspace_label] = repos
            continue

        result_section: dict[str, str | dict[str, YamlValue | _FieldValueT]] = {}
        for repo_name, repo_data in repos.items():
            repo_path: pathlib.Path | None = None
            if isinstance(repo_data, collections.abc.Mapping):
                raw_path = repo_data.get("path")
                if isinstance(raw_path, (str, pathlib.Path)):
                    try:
                        repo_path = expand_user(pathlib.Path(raw_path))
                    except UnknownHomeError as error:
                        msg = f"{workspace_label!r} -> {repo_name!r} -> path: {error}"
                        raise VCSPullError(msg) from error
            if repo_path is None and base_dirs and workspace_label in base_dirs:
                target_name = repo_name
                if isinstance(repo_data, collections.abc.Mapping):
                    raw_name = repo_data.get("name")
                    if isinstance(raw_name, str) and raw_name:
                        target_name = raw_name
                repo_path = base_dirs[workspace_label] / target_name

            new_entry, warnings = restyle_repo_entry(
                repo_name,
                repo_data,
                style=style,
                repo_path=repo_path,
            )
            all_warnings.extend(warnings)

            if new_entry != repo_data:
                change_count += 1

            result_section[repo_name] = new_entry

        result[workspace_label] = result_section

    return result, change_count, all_warnings
