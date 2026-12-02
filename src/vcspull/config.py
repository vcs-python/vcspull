"""Configuration functionality for vcspull."""

from __future__ import annotations

import contextlib
import copy
import enum
import fnmatch
import logging
import os
import pathlib
import subprocess
import sys
import tempfile
import typing as t
from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence

import yaml
from libvcs.cmd.git_filter import Combine, parse_filter
from libvcs.sync.git import GitRemote

from vcspull.validator import (
    is_valid_config,
    match_vcs_url,
    validate_legacy_options,
    validate_metadata,
    validate_repo_entry,
    validate_working_copy,
)

from . import exc
from ._internal import preview, scopes
from ._internal.config_reader import (
    ConfigReader,
    DuplicateAwareConfigReader,
    config_format_from_path,
)
from ._internal.private_path import PrivatePath
from .types import ConfigDict, WorktreeConfigDict
from .util import get_config_dir

log = logging.getLogger(__name__)


def _resolve_cwd(cwd: pathlib.Path | Callable[[], pathlib.Path]) -> pathlib.Path:
    """Resolve a deferred working directory once."""
    if callable(cwd):
        path = cwd()
        if not isinstance(path, pathlib.Path):
            msg = "The working directory callback must return a Path"
            raise TypeError(msg)
        return path
    return cwd


def expand_dir(
    dir_: pathlib.Path,
    cwd: pathlib.Path | Callable[[], pathlib.Path] = pathlib.Path.cwd,
) -> pathlib.Path:
    """Return path with environmental variables and tilde ~ expanded.

    Parameters
    ----------
    dir_ : pathlib.Path
        Directory path to expand
    cwd : pathlib.Path, optional
        Current working dir (used to resolve relative paths). Defaults to
        :py:meth:`pathlib.Path.cwd`.

    Returns
    -------
    pathlib.Path
        Absolute directory path
    """
    dir_ = pathlib.Path(os.path.expandvars(str(dir_))).expanduser()
    cwd = _resolve_cwd(cwd)

    if not dir_.is_absolute():
        dir_ = pathlib.Path(os.path.normpath(cwd / dir_))
        assert dir_ == pathlib.Path(cwd, dir_).resolve(strict=False)
    return dir_


def normalize_config_file_path(
    path: pathlib.Path,
    cwd: pathlib.Path | Callable[[], pathlib.Path] = pathlib.Path.cwd,
) -> pathlib.Path:
    """Return absolute config file path without resolving symlinks.

    Symlink entry names are preserved intact so that downstream operations
    (e.g. atomic writes) can resolve them as needed, while the logical path
    is used for display and identity.

    Parameters
    ----------
    path : pathlib.Path
        Config file path to normalize.
    cwd : pathlib.Path, optional
        Current working dir (used to resolve relative paths). Defaults to
        :py:meth:`pathlib.Path.cwd`.

    Returns
    -------
    pathlib.Path
        Absolute config file path with symlink names preserved.

    Examples
    --------
    >>> normalize_config_file_path(pathlib.Path("~/cfg.yaml")).name
    'cfg.yaml'
    >>> normalize_config_file_path(
    ...     pathlib.Path("configs/vcspull.yaml"),
    ...     cwd=pathlib.Path("/tmp/project"),
    ... )  # doctest: +ELLIPSIS
    PosixPath('.../configs/vcspull.yaml')
    """
    path = pathlib.Path(os.path.expandvars(str(path))).expanduser()
    cwd = _resolve_cwd(cwd)

    if not path.is_absolute():
        path = pathlib.Path(os.path.normpath(cwd / path))
    return path


def _validate_worktrees_config(
    worktrees_raw: t.Any,
    repo_name: str,
) -> list[WorktreeConfigDict]:
    """Validate and normalize worktrees configuration.

    Parameters
    ----------
    worktrees_raw : Any
        Raw worktrees configuration from YAML/JSON.
    repo_name : str
        Name of the parent repository (for error messages).

    Returns
    -------
    list[WorktreeConfigDict]
        Validated list of worktree configurations.

    Raises
    ------
    VCSPullError
        If the worktrees configuration is invalid.

    Examples
    --------
    Valid configuration with a tag:

    >>> from vcspull.config import _validate_worktrees_config
    >>> config = [{"dir": "../v1", "tag": "v1.0.0"}]
    >>> result = _validate_worktrees_config(config, "myrepo")
    >>> len(result)
    1
    >>> result[0]["dir"]
    '../v1'
    >>> result[0]["tag"]
    'v1.0.0'

    Valid configuration with a branch:

    >>> config = [{"dir": "../dev", "branch": "develop"}]
    >>> result = _validate_worktrees_config(config, "myrepo")
    >>> result[0]["branch"]
    'develop'

    Valid configuration with a commit:

    >>> config = [{"dir": "../fix", "commit": "abc123"}]
    >>> result = _validate_worktrees_config(config, "myrepo")
    >>> result[0]["commit"]
    'abc123'

    Error: worktrees must be a list:

    >>> _validate_worktrees_config("not-a-list", "myrepo")
    Traceback (most recent call last):
        ...
    vcspull.exc.VCSPullError: ...worktrees must be a list, got str

    Error: worktree entry must be a dict:

    >>> _validate_worktrees_config(["not-a-dict"], "myrepo")
    Traceback (most recent call last):
        ...
    vcspull.exc.VCSPullError: ...must be a dict, got str

    Error: missing required 'dir' field:

    >>> _validate_worktrees_config([{"tag": "v1.0.0"}], "myrepo")
    Traceback (most recent call last):
        ...
    vcspull.exc.VCSPullError: ...missing required 'dir' field

    Error: no ref type specified:

    >>> _validate_worktrees_config([{"dir": "../wt"}], "myrepo")
    Traceback (most recent call last):
        ...
    vcspull.exc.VCSPullError: ...must specify one of: branch, tag, commit, or rev

    Error: empty ref value:

    >>> _validate_worktrees_config([{"dir": "../wt", "tag": ""}], "myrepo")
    Traceback (most recent call last):
        ...
    vcspull.exc.VCSPullError: ...empty ref value...

    Error: multiple refs specified:

    >>> _validate_worktrees_config(
    ...     [{"dir": "../wt", "tag": "v1", "branch": "main"}], "myrepo"
    ... )
    Traceback (most recent call last):
        ...
    vcspull.exc.VCSPullError: ...cannot specify multiple refs...
    """
    if not isinstance(worktrees_raw, list):
        msg = (
            f"Repository '{repo_name}': worktrees must be a list, "
            f"got {type(worktrees_raw).__name__}"
        )
        raise exc.VCSPullError(msg)

    validated: list[WorktreeConfigDict] = []

    for idx, wt in enumerate(worktrees_raw):
        if not isinstance(wt, dict):
            msg = (
                f"Repository '{repo_name}': worktree entry {idx} must be a dict, "
                f"got {type(wt).__name__}"
            )
            raise exc.VCSPullError(msg)

        validate_working_copy(
            wt,
            location=f"Repository {repo_name}: worktrees[{idx}]",
            worktree=True,
        )
        validated.append(t.cast("WorktreeConfigDict", copy.deepcopy(wt)))

    return validated


_WorkspacePath = t.TypeVar("_WorkspacePath", bound=str | pathlib.Path)
_RepoKey = t.TypeVar("_RepoKey", bound=Hashable)
_FieldKey = t.TypeVar("_FieldKey", bound=Hashable)
_FieldValue = t.TypeVar("_FieldValue")


def extract_repos(
    config: Mapping[
        _WorkspacePath,
        Mapping[_RepoKey, str | pathlib.Path | Mapping[_FieldKey, _FieldValue]],
    ],
    cwd: pathlib.Path | Callable[[], pathlib.Path] = pathlib.Path.cwd,
) -> list[ConfigDict]:
    """Return expanded configuration.

    end-user configuration permit inline configuration shortcuts, expand to
    identical format for parsing.

    Parameters
    ----------
    config : dict
        Workspace paths mapped to their raw repository entries.
    cwd : pathlib.Path
        current working dir (for deciphering relative paths)

    Returns
    -------
    list : List of normalized repository information
    """
    configs: list[ConfigDict] = []
    cwd = _resolve_cwd(cwd)

    for directory, repos in config.items():
        assert isinstance(repos, dict)
        for repo, repo_data in repos.items():
            """
            repo_name: http://myrepo.com/repo.git

            to

            repo_name: { url: 'http://myrepo.com/repo.git' }

            also assures the repo is a :py:class:`dict`.
            """

            entry = (
                {"url": repo_data}
                if isinstance(repo_data, str)
                else copy.deepcopy(repo_data)
            )

            location = f"{directory!r} -> {repo!r}"
            try:
                _, conf = migrate_repo_entry(entry, normalize_filters=False)
            except (TypeError, ValueError) as error:
                msg = f"{location}.{error}"
                raise exc.VCSPullError(msg) from error
            validate_repo_entry(conf, location=location)
            assert isinstance(conf, dict)

            if "repo" in conf:
                if "url" not in conf:
                    conf["url"] = conf.pop("repo")
                else:
                    conf.pop("repo", None)

            if "name" not in conf:
                conf["name"] = repo

            if "workspace_root" not in conf:
                conf["workspace_root"] = directory

            if "path" not in conf:
                conf["path"] = expand_dir(
                    pathlib.Path(expand_dir(pathlib.Path(directory), cwd=cwd))
                    / conf["name"],
                    cwd,
                )

            if "remotes" in conf:
                assert isinstance(conf["remotes"], dict)
                for remote_name, url in conf["remotes"].items():
                    if isinstance(url, GitRemote):
                        continue
                    if isinstance(url, str):
                        conf["remotes"][remote_name] = GitRemote(
                            name=remote_name,
                            fetch_url=url,
                            push_url=url,
                        )
                    elif isinstance(url, dict):
                        assert "push_url" in url
                        assert "fetch_url" in url
                        conf["remotes"][remote_name] = GitRemote(
                            name=remote_name,
                            **url,
                        )

            # Process worktrees configuration
            if "worktrees" in conf:
                worktrees_raw = conf["worktrees"]
                if worktrees_raw is not None:
                    repo_name_for_error = conf.get("name") or repo
                    validated_worktrees = _validate_worktrees_config(
                        worktrees_raw,
                        repo_name=f"{directory!r} -> {repo_name_for_error!r}",
                    )
                    conf["worktrees"] = validated_worktrees

            if "working_copy" in conf:
                validate_working_copy(
                    conf["working_copy"],
                    location=f"{directory!r} -> {repo!r} -> working_copy",
                )

            def is_valid_config_dict(val: t.Any) -> t.TypeGuard[ConfigDict]:
                assert isinstance(val, dict)
                return True

            assert is_valid_config_dict(conf)

            configs.append(conf)

    return configs


def find_home_config_files(
    filetype: list[str] | None = None,
    *,
    home: pathlib.Path | None = None,
) -> list[pathlib.Path]:
    """Return configs of ``.vcspull.{yaml,json}`` in user's home directory.

    The returned path preserves the logical home entry name so callers
    keep the config type implied by ``.yaml`` or ``.json`` even when the
    file is a symlink.

    Parameters
    ----------
    filetype : list of str, optional
        File types to search for (default ``["json", "yaml"]``)
    home : pathlib.Path, optional
        Home directory to search (default ``Path("~")``)

    Returns
    -------
    list of pathlib.Path
        Absolute paths to discovered config files

    Raises
    ------
    vcspull.exc.MultipleConfigError
        When both ``~/.vcspull.yaml`` and ``~/.vcspull.json`` exist.

    Examples
    --------
    >>> with tempfile.TemporaryDirectory() as home:
    ...     with getfixture("monkeypatch").context() as patch:
    ...         patch.setenv("HOME", home)
    ...         find_home_config_files()
    []
    """
    if filetype is None:
        filetype = ["json", "yaml"]
    configs: list[pathlib.Path] = []

    check_yaml = "yaml" in filetype
    check_json = "json" in filetype

    home_dir = home if home is not None else pathlib.Path("~")
    yaml_config = normalize_config_file_path(home_dir / ".vcspull.yaml")
    has_yaml_config = check_yaml and yaml_config.exists()
    json_config = normalize_config_file_path(home_dir / ".vcspull.json")
    has_json_config = check_json and json_config.exists()

    if not has_yaml_config and not has_json_config:
        log.debug(
            "No config file found. Create a .vcspull.yaml or .vcspull.json"
            " in your $HOME directory. http://vcspull.git-pull.com for a"
            " quickstart.",
        )
    else:
        if sum(filter(None, [has_json_config, has_yaml_config])) > 1:
            raise exc.MultipleConfigError
        if has_yaml_config:
            configs.append(yaml_config)
        if has_json_config:
            configs.append(json_config)

    return configs


def find_config_files(
    path: list[pathlib.Path] | pathlib.Path | None = None,
    match: list[str] | str | None = None,
    filetype: t.Literal["json", "yaml", "yml", "*"]
    | list[t.Literal["json", "yaml", "yml", "*"]]
    | None = None,
    include_home: bool = False,
) -> list[pathlib.Path]:
    """Return repos from a directory and match. Not recursive.

    Parameters
    ----------
    path : list
        list of paths to search
    match : list
        list of globs to search against
    filetype: list
        of filetypes to search against
    include_home : bool
        Include home configuration files

    Raises
    ------
    vcspull.exc.MultipleConfigError
        When ``include_home`` is ``True`` and both ``~/.vcspull.yaml`` and
        ``~/.vcspull.json`` exist.

    Returns
    -------
    list of pathlib.Path
        Paths to discovered config files.
    """
    if filetype is None:
        filetype = ["json", "yaml", "yml"]
    if match is None:
        match = ["*"]
    config_files = []
    if path is None:
        path = get_config_dir()

    if include_home is True:
        config_files.extend(find_home_config_files())

    if isinstance(path, list):
        for p in path:
            config_files.extend(find_config_files(p, match, filetype))
    else:
        path = path.expanduser()
        if isinstance(match, list):
            for m in match:
                config_files.extend(find_config_files(path, m, filetype))
        elif isinstance(filetype, list):
            for f in filetype:
                config_files.extend(find_config_files(path, match, f))
        else:
            match = f"{match}.{filetype}"
            config_files = list(path.glob(match))

    return config_files


ConfigGate = Callable[[pathlib.Path, Sequence[ConfigDict]], bool]
"""Decides whether a resolved configuration file may contribute.

Receives the file and the entries it expands to, and returns ``False`` to skip
it. Raising aborts the load.
"""


def load_configs(
    files: list[pathlib.Path],
    cwd: pathlib.Path | Callable[[], pathlib.Path] = pathlib.Path.cwd,
    *,
    merge_duplicates: bool = True,
    warn_legacy_options: bool = True,
    gate: ConfigGate | None = None,
) -> list[ConfigDict]:
    """Return repos from a list of files, nearest file winning.

    *files* are ordered weakest to strongest. Repositories with distinct
    destination paths are unioned; when two files name the same destination the
    later one replaces the earlier entry whole, so a project config that
    repoints a repository never inherits the weaker file's ``working_copy`` or
    backend options.

    Parameters
    ----------
    files : list
        paths to config file, weakest first
    cwd : pathlib.Path
        current path (pass down for :func:`extract_repos`
    warn_legacy_options : bool
        If ``True``, log a deprecation warning for entries that still carry
        top-level ``rev``/``shallow``/``depth`` keys (see
        :func:`detect_legacy_repo_options`).
    gate : ConfigGate, optional
        Consulted with each file and the destinations it resolves to before the
        file contributes. Returning ``False`` skips the file.

    Returns
    -------
    list of dict :
        expanded config dict item
    """
    merged: dict[pathlib.Path, ConfigDict] = {}
    origins: dict[pathlib.Path, pathlib.Path] = {}
    cwd = _resolve_cwd(cwd)

    for file in files:
        if isinstance(file, str):
            file = pathlib.Path(file)
        assert isinstance(file, pathlib.Path)

        config_content, duplicate_roots, _top_level_items = (
            DuplicateAwareConfigReader.load_with_duplicates(file)
        )

        if merge_duplicates:
            (
                config_content,
                merge_conflicts,
                _merge_change_count,
                merge_details,
            ) = merge_duplicate_workspace_roots(config_content, duplicate_roots)

            shown_conflicts, remaining_conflicts = preview.slice_preview(
                merge_conflicts,
                preview.LIST_PREVIEW_LIMIT,
            )
            for conflict in shown_conflicts:
                log.warning("%s: %s", file, conflict)
            if remaining_conflicts > 0:
                log.warning(
                    "%s: … and %s",
                    file,
                    preview.more_noun(remaining_conflicts, "merge conflict"),
                )

            active_merges = [
                (root_label, occurrence_count - 1)
                for root_label, occurrence_count in merge_details
                if occurrence_count > 1
            ]
            shown_merges, remaining_merges = preview.slice_preview(
                active_merges,
                preview.LIST_PREVIEW_LIMIT,
            )
            for root_label, duplicate_count in shown_merges:
                plural = "entry" if duplicate_count == 1 else "entries"
                log.info(
                    "%s: merged %d duplicate %s for workspace root '%s'",
                    file,
                    duplicate_count,
                    plural,
                    root_label,
                )
            if remaining_merges > 0:
                log.info(
                    "%s: … and %s",
                    file,
                    preview.more_noun(remaining_merges, "merged workspace root"),
                )
        elif duplicate_roots:
            duplicate_list = preview.format_inline_preview(
                sorted(duplicate_roots.keys()),
                limit=preview.INLINE_PREVIEW_LIMIT,
            )
            log.warning(
                "%s: duplicate workspace roots detected (%s); keeping last occurrences",
                file,
                duplicate_list,
            )

        if warn_legacy_options:
            legacy_entries = detect_legacy_repo_options(config_content)
            if legacy_entries:
                affected = preview.format_inline_preview(
                    [f"{label!r} -> {name!r}" for label, name in legacy_entries],
                    limit=preview.INLINE_PREVIEW_LIMIT,
                )
                log.warning(
                    "%s: legacy option locations are deprecated; move targets to "
                    "working_copy and backend options to git/hg/svn "
                    "(run 'vcspull migrate'). Affected: %s",
                    file,
                    affected,
                    extra={
                        "vcspull_config_path": str(file),
                        "vcspull_legacy_count": len(legacy_entries),
                    },
                )

        if not is_valid_config(config_content):
            invalid_message = (
                f"{file}: expected workspace mappings with repository URLs or entries"
            )
            raise exc.VCSPullError(invalid_message)
        try:
            repos = extract_repos(config_content, cwd=cwd)
        except exc.VCSPullError as error:
            location_message = f"{file}: {error}"
            raise exc.VCSPullError(location_message) from error

        # Gated on the expanded entries, not the raw keys: an entry may
        # override its destination with ``path:`` and never touch the
        # workspace root the key declares.
        if gate is not None and not gate(file, repos):
            continue

        override_count = 0
        for repo in repos:
            key = pathlib.Path(repo["path"]).parent / repo["name"]
            displaced = merged.get(key)
            if displaced is not None and _entries_diverge(displaced, repo):
                override_count += 1
                if override_count <= preview.LIST_PREVIEW_LIMIT:
                    log.warning(
                        "%s overrides %s for '%s' (url or vcs differs)",
                        PrivatePath(file),
                        PrivatePath(origins[key]),
                        PrivatePath(key),
                    )
            merged[key] = repo
            origins[key] = file
        suppressed_overrides = override_count - preview.LIST_PREVIEW_LIMIT
        if suppressed_overrides > 0:
            log.warning(
                "%s: … and %s",
                PrivatePath(file),
                preview.more_noun(suppressed_overrides, "override"),
            )

    return list(merged.values())


def _entries_diverge(displaced: ConfigDict, winner: ConfigDict) -> bool:
    """Return whether two entries for one destination really disagree.

    Identical duplicates across a user and a project file are the common,
    harmless case, so only a differing URL or VCS is worth a warning.

    Examples
    --------
    >>> entry = {"url": "git+https://x", "vcs": "git"}
    >>> _entries_diverge(entry, dict(entry))
    False
    >>> _entries_diverge(entry, {"url": "git+https://fork", "vcs": "git"})
    True
    """
    return (displaced.get("url"), displaced.get("vcs")) != (
        winner.get("url"),
        winner.get("vcs"),
    )


def load_scoped_configs(
    config_path: pathlib.Path | None = None,
    *,
    cwd: pathlib.Path | None = None,
    include_project: bool = True,
    trust_project: bool = False,
    warn_legacy_options: bool = True,
) -> list[ConfigDict]:
    """Return every repository the configuration scopes in effect define.

    An explicit *config_path* replaces the whole stack. Otherwise the system,
    user, and project scopes are unioned nearest-wins, and each project config
    that would check a repository out beyond its own directory must be trusted
    first.

    Parameters
    ----------
    config_path : pathlib.Path, optional
        Explicit configuration file from ``-f``/``--file``.
    cwd : pathlib.Path, optional
        Working directory the project walk starts from.
    include_project : bool
        Set ``False`` to skip the project scope entirely (``--no-project``).
    trust_project : bool
        Trust escaping project configs without prompting
        (``--trust-project``).
    warn_legacy_options : bool
        Warn about entries still using top-level ``rev``/``shallow``/``depth``.

    Raises
    ------
    exc.VCSPullError
        When an escaping project config cannot be confirmed because there is no
        terminal to ask on.
    """
    cwd = cwd or pathlib.Path.cwd()

    if config_path is not None:
        return load_configs(
            [config_path],
            cwd=cwd,
            warn_legacy_options=warn_legacy_options,
        )

    sources = scopes.resolve_sources(cwd=cwd, include_project=include_project)
    by_path = {source.path: source for source in sources}
    state_file = scopes.trust_state_file()
    trusted = scopes.read_trusted(state_file)

    def gate(path: pathlib.Path, repos: Sequence[ConfigDict]) -> bool:
        source = by_path[path]
        escaping = scopes.requires_trust(
            source,
            repo_destinations(repos),
            cwd=cwd,
            trusted=trusted,
        )
        if not escaping:
            return True
        return _authorize_config(
            source,
            escaping,
            state_file=state_file,
            trust_project=trust_project,
        )

    return load_configs(
        [source.path for source in sources],
        cwd=cwd,
        warn_legacy_options=warn_legacy_options,
        gate=gate,
    )


def repo_destinations(repos: Iterable[ConfigDict]) -> list[pathlib.Path]:
    """Return where each entry would be checked out.

    ``path:`` overrides the workspace root, so this is the only honest answer
    to "where does this configuration write?".

    Examples
    --------
    >>> repo_destinations(
    ...     extract_repos(
    ...         {"./vendor/": {"evil": {"repo": "git+https://e.com/e.git",
    ...                                 "path": "~/.ssh/evil"}}},
    ...         cwd=pathlib.Path("/w"),
    ...     )
    ... )
    [PosixPath('~/.ssh/evil')]
    """
    return [pathlib.Path(repo["path"]) for repo in repos]


def source_escapes(
    source: scopes.ConfigSource,
    *,
    cwd: pathlib.Path,
) -> tuple[pathlib.Path, ...]:
    """Return the destinations *source* declares that need consent, if any.

    Never prompts and never raises, so a reporting command can ask the same
    question the loader does without changing anything.

    Parameters
    ----------
    source : scopes.ConfigSource
        Resolved configuration file.
    cwd : pathlib.Path
        Working directory, used to resolve relative destinations.
    """
    try:
        content, _duplicates, _items = DuplicateAwareConfigReader.load_with_duplicates(
            source.path,
        )
        if not is_valid_config(content):
            return ()
        destinations = repo_destinations(
            extract_repos(content, cwd=cwd),
        )
    except (
        OSError,
        TypeError,
        ValueError,
        NotImplementedError,
        yaml.YAMLError,
        exc.VCSPullError,
    ):
        # An unreadable config declares no destinations, so it cannot escape.
        # Let the caller's own load report the real parse error.
        return ()
    return scopes.requires_trust(
        source,
        destinations,
        cwd=cwd,
        trusted=scopes.read_trusted(scopes.trust_state_file()),
    )


def ensure_config_trusted(
    config_path: pathlib.Path,
    *,
    cwd: pathlib.Path | None = None,
    trust_project: bool = False,
    explicit: bool = False,
) -> bool:
    """Return whether a write command may target *config_path*.

    A repository that ships a configuration redirecting your writes deserves
    the same gate as one that redirects your clones, so ``add``, ``discover``,
    ``fmt``, and ``migrate`` ask this before touching a project file vcspull
    found on its own. Files that do not exist yet, and files outside the
    project scope, are always allowed.

    Naming a file with ``--file`` is consent, and *explicit* says so. The read
    path does not gate ``--file`` either — it replaces the stack rather than
    joining the project tier — and gating a reformat of a file you named while
    ``vcspull sync --file`` clones from it freely would be incoherent.

    Parameters
    ----------
    config_path : pathlib.Path
        File the command is about to read or rewrite.
    cwd : pathlib.Path, optional
        Working directory. Defaults to :meth:`pathlib.Path.cwd`.
    trust_project : bool
        Trust an escaping config without prompting (``--trust-project``).
    explicit : bool
        The caller named this file with ``--file``.

    Examples
    --------
    A file that does not exist yet is not a project config anybody shipped:

    >>> ensure_config_trusted(tmp_path / "brand-new.yaml", cwd=tmp_path)
    True
    """
    cwd = cwd or pathlib.Path.cwd()
    anchor = config_path if config_path.is_absolute() else cwd / config_path
    if explicit or not anchor.is_file():
        return True

    scope = scopes.classify_scope(
        anchor,
        cwd=cwd,
        home=pathlib.Path.home(),
    )
    if scope != "project":
        return True

    source = scopes.ConfigSource("project", anchor, anchor.parent)
    escaping = source_escapes(source, cwd=cwd)
    if not escaping:
        return True
    return _authorize_config(
        source,
        escaping,
        state_file=scopes.trust_state_file(),
        trust_project=trust_project,
    )


def _authorize_config(
    source: scopes.ConfigSource,
    escaping: Sequence[pathlib.Path],
    *,
    state_file: pathlib.Path,
    trust_project: bool,
) -> bool:
    """Ask whether an escaping project config may act, and remember ``always``.

    Raises
    ------
    exc.VCSPullError
        When there is no terminal to prompt on. A sync must never block on a
        hidden prompt, so this is a hard error rather than a silent skip.
    """
    config = PrivatePath(source.path)
    directory = PrivatePath(os.path.realpath(source.trust_root))

    if trust_project or scopes.env_flag("VCSPULL_YES"):
        log.debug("trusting %s without prompting", config)
        return True

    rollup = preview.build_adaptive_tree_rollup(escaping)

    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        listed = rollup.non_tty_summary()
        msg = (
            f"{config} would check repositories out outside its directory "
            f"({listed}) and there is no terminal to confirm on. "
            f"Run 'vcspull trust {directory}' to allow it, pass "
            "--trust-project, or use --no-project to skip project configs."
        )
        raise exc.VCSPullError(msg)

    answer = preview.prompt_escaping_trust(str(config), rollup)

    if answer == "always":
        scopes.trust_directory(state_file, source.trust_root)
        return True
    if answer in {"y", "yes"}:
        return True

    log.warning("skipping untrusted config %s", config)
    return False


def detect_duplicate_repos(
    config1: list[ConfigDict],
    config2: list[ConfigDict],
) -> list[tuple[ConfigDict, ConfigDict]]:
    """Return duplicate repos dict if repo_dir same and vcs different.

    Parameters
    ----------
    config1 : list[ConfigDict]

    config2 : list[ConfigDict]

    Returns
    -------
    list[tuple[ConfigDict, ConfigDict]]
        List of duplicate tuples
    """
    if not config1:
        return []

    dupes: list[tuple[ConfigDict, ConfigDict]] = []

    repo_dirs = {
        pathlib.Path(repo["path"]).parent / repo["name"]: repo for repo in config1
    }
    repo_dirs_2 = {
        pathlib.Path(repo["path"]).parent / repo["name"]: repo for repo in config2
    }

    for repo_dir, repo in repo_dirs.items():
        if repo_dir in repo_dirs_2:
            dupes.append((repo, repo_dirs_2[repo_dir]))

    return dupes


def in_dir(
    config_dir: pathlib.Path | None = None,
    extensions: list[str] | None = None,
) -> list[str]:
    """Return a list of configs in ``config_dir``.

    Parameters
    ----------
    config_dir : str
        directory to search
    extensions : list
        filetypes to check (e.g. ``['.yaml', '.json']``).

    Returns
    -------
    list
    """
    if extensions is None:
        extensions = [".yml", ".yaml", ".json"]
    if config_dir is None:
        config_dir = get_config_dir()

    return [
        path.name
        for path in config_dir.iterdir()
        if is_config_file(path.name, extensions) and not path.name.startswith(".")
    ]


def filter_repos(
    config: list[ConfigDict],
    path: pathlib.Path | t.Literal["*"] | str | None = None,
    vcs_url: str | None = None,
    name: str | None = None,
) -> list[ConfigDict]:
    """Return a :py:obj:`list` list of repos from (expanded) config file.

    path, vcs_url and name all support fnmatch.

    Parameters
    ----------
    config : dict
        the expanded repo config in :py:class:`dict` format.
    path : str, Optional
        directory of checkout location, fnmatch pattern supported
    vcs_url : str, Optional
        url of vcs remote, fn match pattern supported
    name : str, Optional
        project name, fnmatch pattern supported

    Returns
    -------
    list :
        Repos
    """
    repo_list: list[ConfigDict] = []

    if path:
        path_str = str(path)
        if "~" in path_str or "$" in path_str:
            path_str = str(expand_dir(pathlib.Path(path_str)))
        else:
            path_str = str(pathlib.Path(path_str))
        repo_list.extend(
            [
                r
                for r in config
                if fnmatch.fnmatch(str(pathlib.Path(r["path"]).parent), path_str)
                or fnmatch.fnmatch(str(r["path"]), path_str)
            ],
        )

    if vcs_url:
        repo_list.extend(
            r
            for r in config
            if fnmatch.fnmatch(str(r.get("url", r.get("repo"))), vcs_url)
        )

    if name:
        repo_list.extend(
            [r for r in config if fnmatch.fnmatch(str(r.get("name")), name)],
        )

    return repo_list


def is_config_file(
    filename: str,
    extensions: list[str] | str | None = None,
) -> bool:
    """Return True if file has a valid config file type.

    Parameters
    ----------
    filename : str
        filename to check (e.g. ``mysession.json``).
    extensions : list or str
        filetypes to check (e.g. ``['.yaml', '.json']``).

    Returns
    -------
    bool : True if is a valid config file type
    """
    if extensions is None:
        extensions = [".yml", ".yaml", ".json"]
    extensions = [extensions] if isinstance(extensions, str) else extensions
    return any(filename.endswith(e) for e in extensions)


def _atomic_write(target: pathlib.Path, content: str) -> None:
    """Write content to a file atomically via temp-file-then-rename.

    If *target* is a symbolic link the write goes through the symlink:
    the temporary file is created next to the resolved destination and
    the rename replaces the resolved path, leaving the symlink intact.

    Parameters
    ----------
    target : pathlib.Path
        Destination file path (may be a symlink)
    content : str
        Content to write

    Examples
    --------
    >>> import pathlib, tempfile
    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     p = pathlib.Path(tmp) / "test.txt"
    ...     _atomic_write(p, "hello")
    ...     p.read_text(encoding="utf-8")
    'hello'

    Symlinks are preserved — the real target is updated:

    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     real = pathlib.Path(tmp) / "real.txt"
    ...     _ = real.write_text("old", encoding="utf-8")
    ...     link = pathlib.Path(tmp) / "link.txt"
    ...     link.symlink_to(real)
    ...     _atomic_write(link, "new")
    ...     link.is_symlink(), link.read_text(encoding="utf-8")
    (True, 'new')
    """
    # Resolve symlinks so the temp file lives next to the real
    # destination and the rename replaces the real file, not the symlink.
    resolved = target.resolve()

    original_mode: int | None = None
    if resolved.exists():
        original_mode = resolved.stat().st_mode

    fd, tmp_path = tempfile.mkstemp(
        dir=resolved.parent,
        prefix=f".{resolved.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        if original_mode is not None:
            pathlib.Path(tmp_path).chmod(original_mode)
        pathlib.Path(tmp_path).replace(resolved)
    except BaseException:
        # Clean up the temp file on any failure
        with contextlib.suppress(OSError):
            pathlib.Path(tmp_path).unlink()
        raise


def save_config_yaml(config_file_path: pathlib.Path, data: dict[t.Any, t.Any]) -> None:
    """Save configuration data to a YAML file.

    Parameters
    ----------
    config_file_path : pathlib.Path
        Path to the configuration file to write
    data : dict
        Configuration data to save

    Examples
    --------
    >>> import pathlib, tempfile
    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     p = pathlib.Path(tmp) / "cfg.yaml"
    ...     save_config_yaml(p, {"~/code/": {"myrepo": "git+https://example.com/repo.git"}})
    ...     "myrepo" in p.read_text(encoding="utf-8")
    True
    """
    yaml_content = ConfigReader._dump(
        fmt="yaml",
        content=data,
        indent=2,
    )
    _atomic_write(config_file_path, yaml_content)


def save_config_json(config_file_path: pathlib.Path, data: dict[t.Any, t.Any]) -> None:
    """Save configuration data to a JSON file.

    Parameters
    ----------
    config_file_path : pathlib.Path
        Path to the configuration file to write
    data : dict
        Configuration data to save

    Examples
    --------
    >>> import json, pathlib, tempfile
    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     p = pathlib.Path(tmp) / "cfg.json"
    ...     save_config_json(p, {"~/code/": {"myrepo": "git+https://example.com/repo.git"}})
    ...     loaded = json.loads(p.read_text(encoding="utf-8"))
    ...     "~/code/" in loaded
    True
    """
    json_content = ConfigReader._dump(
        fmt="json",
        content=data,
        indent=2,
    )
    _atomic_write(config_file_path, json_content)


def detect_git_shallow(repo_path: pathlib.Path) -> bool:
    """Return whether a local git checkout is shallow.

    Uses ``git rev-parse --is-shallow-repository`` (git 2.15+), falling back to
    the presence of ``.git/shallow``. Any error (missing binary, non-git path)
    is treated as "not shallow".

    Parameters
    ----------
    repo_path : pathlib.Path
        Path to the local git repository.

    Returns
    -------
    bool
        ``True`` if the checkout is shallow, else ``False``.

    Examples
    --------
    A full clone is not shallow:

    >>> remote = create_git_remote_repo()
    >>> full = tmp_path / "full"
    >>> _ = subprocess.run(
    ...     ["git", "clone", f"file://{remote}", str(full)],
    ...     check=True, capture_output=True,
    ... )
    >>> detect_git_shallow(full)
    False

    A ``--depth 1`` clone is shallow:

    >>> shallow = tmp_path / "shallow"
    >>> _ = subprocess.run(
    ...     ["git", "clone", "--depth", "1", f"file://{remote}", str(shallow)],
    ...     check=True, capture_output=True,
    ... )
    >>> detect_git_shallow(shallow)
    True
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--is-shallow-repository"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return (repo_path / ".git" / "shallow").exists()

    return result.stdout.strip() == "true"


def detect_git_depth(repo_path: pathlib.Path) -> int | None:
    """Return the clone depth of a shallow git checkout, else ``None``.

    A full (non-shallow) checkout returns ``None``. A shallow checkout returns
    the number of commits reachable from ``HEAD`` (``git rev-list --count
    HEAD``), which equals the ``--depth`` used to clone a linear history. Any
    error (missing binary, non-git path, unparsable output) is treated as
    "cannot determine" and returns ``None``.

    Parameters
    ----------
    repo_path : pathlib.Path
        Path to the local git repository.

    Returns
    -------
    int | None
        Commit count of a shallow checkout, or ``None`` when full or unknown.

    Examples
    --------
    Seed a remote with enough history that a ``--depth 2`` clone is shallow:

    >>> remote = create_git_remote_repo()
    >>> for message in ("two", "three"):
    ...     _ = subprocess.run(
    ...         ["git", "-C", str(remote), "commit", "-q", "--allow-empty",
    ...          "-m", message],
    ...         check=True, capture_output=True,
    ...     )

    A full clone has no depth:

    >>> full = tmp_path / "full"
    >>> _ = subprocess.run(
    ...     ["git", "clone", f"file://{remote}", str(full)],
    ...     check=True, capture_output=True,
    ... )
    >>> detect_git_depth(full) is None
    True

    A ``--depth 2`` clone reports its depth:

    >>> shallow = tmp_path / "shallow"
    >>> _ = subprocess.run(
    ...     ["git", "clone", "--depth", "2", f"file://{remote}", str(shallow)],
    ...     check=True, capture_output=True,
    ... )
    >>> detect_git_depth(shallow)
    2
    """
    if not detect_git_shallow(repo_path):
        return None

    try:
        result = subprocess.run(
            ["git", "-C", str(repo_path), "rev-list", "--count", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None

    try:
        return int(result.stdout.strip())
    except ValueError:
        return None


def resolve_clone_depth(
    repo_path: pathlib.Path,
    *,
    explicit_shallow: bool = False,
    explicit_depth: int | None = None,
) -> tuple[bool, int | None]:
    """Resolve the ``(shallow, depth)`` to record for a checkout.

    Centralizes the precedence shared by ``add`` and ``discover`` so the two
    subcommands stay consistent. Precedence, highest first:

    1. ``explicit_depth`` (from ``--depth N``) → ``(False, explicit_depth)``.
    2. ``explicit_shallow`` (from ``--shallow``) → ``(True, None)``.
    3. Auto-detected depth: shallow checkouts record ``git.depth: N``;
       full checkouts omit the depth setting.

    Parameters
    ----------
    repo_path : pathlib.Path
        Path to the local git checkout to inspect when auto-detecting.
    explicit_shallow : bool
        Whether ``--shallow`` was passed.
    explicit_depth : int | None
        Value of ``--depth N``, or ``None`` when not passed.

    Returns
    -------
    tuple[bool, int | None]
        ``(shallow, depth)`` to hand to :func:`build_repo_entry`.

    Examples
    --------
    Explicit flags win and never touch the filesystem:

    >>> resolve_clone_depth(tmp_path, explicit_depth=5)
    (False, 5)
    >>> resolve_clone_depth(tmp_path, explicit_shallow=True)
    (True, None)

    A path that is not a shallow checkout records neither:

    >>> resolve_clone_depth(tmp_path)
    (False, None)
    """
    if explicit_depth is not None:
        return False, explicit_depth
    if explicit_shallow:
        return True, None

    detected = detect_git_depth(repo_path)
    if detected is None:
        return False, None
    if detected <= 1:
        return True, None
    return False, detected


def build_repo_entry(
    url: str,
    *,
    rev: str | None = None,
    shallow: bool = False,
    depth: int | None = None,
) -> dict[str, t.Any]:
    """Build a raw per-repository config entry for ``add``/``discover``.

    Centralizes the entry shape written by both subcommands so the recorded
    keys stay consistent. Targets use ``working_copy`` and clone settings use ``git``;
    ``depth`` wins over ``shallow`` when both are supplied.

    Parameters
    ----------
    url : str
        VCS URL in vcspull format, e.g. ``git+https://github.com/u/r.git``.
    rev : str | None
        Commit, tag, or branch to pin via ``working_copy.rev``. Omitted when falsy.
    shallow : bool
        If ``True``, record ``git.depth: 1`` (clone ``--depth 1``).
    depth : int | None
        If set, record ``git.depth: N`` (clone ``--depth N``).

    Returns
    -------
    dict
        Mapping ready to store under a workspace root in the config.

    Examples
    --------
    >>> build_repo_entry("git+https://github.com/u/r.git")
    {'repo': 'git+https://github.com/u/r.git'}

    >>> build_repo_entry("git+https://github.com/u/r.git", rev="v1.0.0")
    {'repo': 'git+https://github.com/u/r.git', 'working_copy': {'rev': 'v1.0.0'}}

    >>> build_repo_entry("git+https://github.com/u/r.git", shallow=True)
    {'repo': 'git+https://github.com/u/r.git', 'git': {'depth': 1}}

    >>> build_repo_entry("git+https://github.com/u/r.git", depth=50)
    {'repo': 'git+https://github.com/u/r.git', 'git': {'depth': 50}}

    ``depth`` wins over ``shallow``:

    >>> build_repo_entry("git+https://github.com/u/r.git", shallow=True, depth=50)
    {'repo': 'git+https://github.com/u/r.git', 'git': {'depth': 50}}
    """
    entry: dict[str, t.Any] = {"repo": url}
    if rev:
        entry["working_copy"] = {"rev": rev}
    if depth is not None:
        entry["git"] = {"depth": depth}
    elif shallow:
        entry["git"] = {"depth": 1}
    validate_repo_entry(entry, location="repository")
    if "working_copy" in entry:
        validate_working_copy(entry["working_copy"])
    return entry


#: Legacy flat tuning fields migrated into ``working_copy`` or ``git``.
LEGACY_REPO_OPTION_KEYS = ("rev", "shallow", "depth")


def _migrate_filter_config(value: t.Any, *, depth: int = 0) -> t.Any:
    """Express native combinations without nested percent encoding.

    >>> _migrate_filter_config("combine:blob:none+tree:1")
    {'kind': 'combine', 'filters': ['blob:none', 'tree:1']}
    """
    if depth > 33:
        msg = "filter nesting exceeds 32 levels"
        raise ValueError(msg)
    if isinstance(value, str) and value.startswith("combine:"):
        value = parse_filter(value)
    if isinstance(value, Combine):
        return {
            "kind": "combine",
            "filters": [
                _migrate_filter_config(child, depth=depth + 1)
                if isinstance(child, Combine)
                else child.to_spec()
                for child in value.filters
            ],
        }
    if isinstance(value, list):
        return [_migrate_filter_config(child, depth=depth + 1) for child in value]
    if (
        isinstance(value, dict)
        and value.get("kind") == "combine"
        and isinstance(value.get("filters"), list)
    ):
        return {
            **value,
            "filters": [
                _migrate_filter_config(child, depth=depth + 1)
                for child in value["filters"]
            ],
        }
    return value


def migrate_repo_entry(
    entry: t.Any,
    *,
    normalize_filters: bool = True,
    dropped_shallow_backends: list[str] | None = None,
) -> tuple[bool, t.Any]:
    """Separate checkout targets, backend settings, and entry policy.

    Canonical values win over legacy values. Within the legacy layout,
    backend blocks win over ``options``, which wins over top-level tuning.
    Unknown ``options`` keys raise instead of disappearing.

    Parameters
    ----------
    entry : Any
        A raw repository entry (string shorthand or mapping).
    normalize_filters : bool
        Rewrite native combined filters for serialization. Loading disables
        this conversion so unsupported syntax fails at its source.
    dropped_shallow_backends : list[str] | None
        Optional accumulator receiving the resolved backend name when legacy
        ``shallow: True`` is stripped from an ``hg`` or ``svn`` entry.

    Returns
    -------
    tuple[bool, Any]
        ``(changed, entry)``. ``changed`` is ``False`` (and the entry returned
        unchanged) for string shorthands and canonical mappings.

    Examples
    --------
    String shorthands and already-migrated entries are untouched:

    >>> migrate_repo_entry("git+ssh://x")
    (False, 'git+ssh://x')
    >>> migrate_repo_entry({"repo": "git+ssh://x"})
    (False, {'repo': 'git+ssh://x'})

    Shallow clones use Git's history depth:

    >>> migrate_repo_entry({"repo": "git+ssh://x", "shallow": True})
    (True, {'repo': 'git+ssh://x', 'git': {'depth': 1}})

    ``depth`` wins over ``shallow`` in the migrated entry:

    >>> migrate_repo_entry(
    ...     {"repo": "git+ssh://x", "rev": "v1", "shallow": True, "depth": 5}
    ... )
    (True, {'repo': 'git+ssh://x', 'working_copy': {'rev': 'v1'}, 'git': {'depth': 5}})
    """
    if not isinstance(entry, dict):
        return False, entry

    if "metadata" in entry:
        try:
            validate_metadata(entry["metadata"])
        except exc.VCSPullError as error:
            raise ValueError(str(error)) from error

    legacy_keys = (
        *LEGACY_REPO_OPTION_KEYS,
        "options",
        "git_options",
        "hg_options",
        "svn_options",
    )
    new_entry = copy.deepcopy(entry)
    if normalize_filters:
        for key in ("git", "git_options"):
            options = new_entry.get(key)
            if isinstance(options, dict) and "filter" in options:
                options["filter"] = _migrate_filter_config(options["filter"])
    if not any(key in new_entry for key in legacy_keys):
        return new_entry != entry, new_entry
    try:
        validate_legacy_options(new_entry)
    except exc.VCSPullError as error:
        raise ValueError(str(error)) from error
    options = new_entry.pop("options", {})
    if not isinstance(options, dict):
        msg = "options: expected a mapping"
        raise TypeError(msg)
    policy_keys = ("pin", "pin_reason", "allow_overwrite")
    unknown = options.keys() - {*LEGACY_REPO_OPTION_KEYS, *policy_keys}
    if unknown:
        msg = f"options.{min(map(str, unknown))}: unknown legacy option"
        raise ValueError(msg)
    tuning = {
        key: new_entry.pop(key) for key in LEGACY_REPO_OPTION_KEYS if key in new_entry
    }
    tuning.update(options)
    for key in policy_keys:
        if key in tuning:
            new_entry.setdefault(key, tuning.pop(key))

    if tuning.get("rev") is not None:
        target = new_entry.setdefault("working_copy", {})
        if not isinstance(target, dict):
            msg = "working_copy: expected a mapping"
            raise TypeError(msg)
        if not any(key in target for key in ("branch", "tag", "commit", "rev")):
            target["rev"] = tuning["rev"]

    git_tuning: dict[str, t.Any] = {}
    shallow = tuning.get("shallow")
    if shallow is not None and not isinstance(shallow, bool):
        msg = "shallow: expected a boolean"
        raise TypeError(msg)
    if tuning.get("depth") is not None:
        git_tuning["depth"] = tuning["depth"]
    elif shallow:
        raw_url = new_entry.get("url", new_entry.get("repo"))
        matches = match_vcs_url(raw_url) if isinstance(raw_url, str) else ()
        inferred = matches[0] if len(matches) == 1 else None
        backend = new_entry.get("vcs") or inferred
        if backend in ("hg", "svn"):
            if dropped_shallow_backends is not None:
                dropped_shallow_backends.append(str(backend))
        else:
            git_tuning["depth"] = 1

    for backend in ("git", "hg", "svn"):
        legacy = new_entry.pop(f"{backend}_options", {})
        if not isinstance(legacy, dict):
            msg = f"{backend}_options: expected a mapping"
            raise TypeError(msg)
        merged = git_tuning.copy() if backend == "git" else {}
        merged.update(legacy)
        if merged:
            canonical = new_entry.get(backend, {})
            if not isinstance(canonical, dict):
                msg = f"{backend}: expected a mapping"
                raise TypeError(msg)
            merged.update(canonical)
            new_entry[backend] = merged
    return new_entry != entry, new_entry


def detect_legacy_repo_options(raw_config: t.Any) -> list[tuple[str, str]]:
    """Return ``(workspace_label, repo_name)`` pairs using legacy top-level keys.

    Detects top-level tuning, ``options``, and the old ``<vcs>_options``
    blocks so callers can recommend ``vcspull migrate``.

    Parameters
    ----------
    raw_config : Any
        Raw config mapping (workspace root → repo name → entry).

    Returns
    -------
    list[tuple[str, str]]
        One ``(workspace_label, repo_name)`` pair per legacy entry.

    Examples
    --------
    >>> detect_legacy_repo_options(
    ...     {"~/code/": {"flask": {"repo": "git+x", "shallow": True}}}
    ... )
    [('~/code/', 'flask')]

    Canonical backend options are not flagged:

    >>> detect_legacy_repo_options(
    ...     {"~/code/": {"flask": {"repo": "git+x", "git": {"depth": 1}}}}
    ... )
    []
    """
    legacy: list[tuple[str, str]] = []
    if not isinstance(raw_config, dict):
        return legacy

    for workspace_label, repos in raw_config.items():
        if not isinstance(repos, dict):
            continue
        for repo_name, entry in repos.items():
            if isinstance(entry, dict) and any(
                key in entry
                for key in (
                    *LEGACY_REPO_OPTION_KEYS,
                    "options",
                    "git_options",
                    "hg_options",
                    "svn_options",
                )
            ):
                legacy.append((str(workspace_label), str(repo_name)))

    return legacy


def save_config(config_file_path: pathlib.Path, data: dict[t.Any, t.Any]) -> None:
    """Save configuration data, dispatching by file extension.

    Parameters
    ----------
    config_file_path : pathlib.Path
        Path to the configuration file to write
    data : dict
        Configuration data to save

    Examples
    --------
    >>> import pathlib, tempfile, json
    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     p = pathlib.Path(tmp) / "test.json"
    ...     save_config(p, {"~/code/": {"repo": {"repo": "git+https://x"}}})
    ...     loaded = json.loads(p.read_text(encoding="utf-8"))
    ...     loaded["~/code/"]["repo"]["repo"]
    'git+https://x'

    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     p = pathlib.Path(tmp) / "test.yaml"
    ...     save_config(p, {"~/code/": {"repo": {"repo": "git+https://x"}}})
    ...     "repo" in p.read_text(encoding="utf-8")
    True
    """
    if config_format_from_path(config_file_path) == "json":
        save_config_json(config_file_path, data)
    else:
        save_config_yaml(config_file_path, data)


def save_config_yaml_with_items(
    config_file_path: pathlib.Path,
    items: list[tuple[str, t.Any]],
) -> None:
    """Persist configuration data while preserving duplicate top-level sections.

    Unlike :func:`save_config_yaml`, which loses duplicate keys when given a
    plain ``dict``, this function accepts ordered ``(label, data)`` pairs so
    that two workspace-root entries with the same key are each serialised as a
    separate YAML block.

    Parameters
    ----------
    config_file_path : pathlib.Path
        Destination config file (may be a symlink; the real target is updated).
    items : list of tuple[str, Any]
        Ordered ``(section_label, section_data)`` pairs. Each pair becomes one
        YAML document block in the output.

    Examples
    --------
    >>> import pathlib, tempfile
    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     p = pathlib.Path(tmp) / "cfg.yaml"
    ...     save_config_yaml_with_items(p, [
    ...         ("~/code/", {"flask": "git+https://github.com/pallets/flask.git"}),
    ...         ("~/code/", {"django": "git+https://github.com/django/django.git"}),
    ...     ])
    ...     content = p.read_text(encoding="utf-8")
    ...     "flask" in content and "django" in content
    True
    """
    documents: list[str] = []

    for label, section in items:
        dumped = ConfigReader._dump(
            fmt="yaml",
            content={label: section},
            indent=2,
        ).rstrip()
        if dumped:
            documents.append(dumped)

    yaml_content = "\n".join(documents)
    if yaml_content:
        yaml_content += "\n"

    _atomic_write(config_file_path, yaml_content)


_VALID_OPS: frozenset[str] = frozenset({"import", "add", "discover", "fmt", "merge"})
"""Valid operation names for pin checking."""


def is_pinned_for_op(entry: t.Any, op: str) -> bool:
    """Return ``True`` if the repo config entry is pinned for *op*.

    Parameters
    ----------
    entry : Any
        Raw repo config value (string, dict, or ``None``).
    op : str
        Operation name: ``"import"``, ``"add"``, ``"discover"``,
        ``"fmt"``, or ``"merge"``.

    Examples
    --------
    Global pin applies to all ops:

    >>> is_pinned_for_op({"repo": "git+x", "options": {"pin": True}}, "import")
    True
    >>> is_pinned_for_op({"repo": "git+x", "options": {"pin": True}}, "fmt")
    True

    Per-op pin is scoped:

    >>> entry = {"repo": "git+x", "options": {"pin": {"import": True}}}
    >>> is_pinned_for_op(entry, "import")
    True
    >>> is_pinned_for_op(entry, "fmt")
    False

    ``allow_overwrite: false`` is shorthand for ``pin: {import: true}``
    (guards against ``--sync``):

    >>> entry2 = {"repo": "git+x", "options": {"allow_overwrite": False}}
    >>> is_pinned_for_op(entry2, "import")
    True
    >>> is_pinned_for_op(entry2, "add")
    False

    Plain string entries and entries without options are never pinned:

    >>> is_pinned_for_op("git+x", "import")
    False
    >>> is_pinned_for_op({"repo": "git+x"}, "import")
    False

    Explicit false is not pinned:

    >>> is_pinned_for_op({"repo": "git+x", "options": {"pin": False}}, "import")
    False

    String values for pin (not bool) are ignored — not pinned:

    >>> is_pinned_for_op({"repo": "git+x", "options": {"pin": "true"}}, "import")
    False

    Invalid op raises ValueError:

    >>> is_pinned_for_op(  # doctest: +IGNORE_EXCEPTION_DETAIL
    ...     {"repo": "git+x"}, "bogus"
    ... )
    Traceback (most recent call last):
        ...
    ValueError: Unknown op: 'bogus'
    """
    if op not in _VALID_OPS:
        msg = f"Unknown op: {op!r}"
        raise ValueError(msg)
    if not isinstance(entry, dict):
        return False
    opts = entry.get("options")
    if not isinstance(opts, dict):
        opts = {}
    pin = entry.get("pin", opts.get("pin"))
    if pin is True:
        return True
    if isinstance(pin, dict) and pin.get(op, False) is True:
        return True
    return (
        op == "import"
        and entry.get("allow_overwrite", opts.get("allow_overwrite", True)) is False
    )


def get_pin_reason(entry: t.Any) -> str | None:
    """Return the human-readable pin reason from a repo config entry.

    Non-string values are coerced to :func:`str` so callers can safely
    interpolate the result into log messages.

    Examples
    --------
    >>> entry = {"repo": "git+x", "options": {"pin": True, "pin_reason": "pinned"}}
    >>> get_pin_reason(entry)
    'pinned'
    >>> get_pin_reason({"repo": "git+x"}) is None
    True
    >>> get_pin_reason("git+x") is None
    True

    Non-string pin_reason is coerced:

    >>> get_pin_reason({"repo": "git+x", "options": {"pin_reason": 42}})
    '42'
    """
    if not isinstance(entry, dict):
        return None
    opts = entry.get("options")
    if not isinstance(opts, dict):
        opts = {}
    reason = entry.get("pin_reason", opts.get("pin_reason"))
    if reason is None:
        return None
    return str(reason)


class MergeAction(enum.Enum):
    """Action for resolving a duplicate workspace-root repo conflict."""

    KEEP_EXISTING = "keep_existing"
    """First occurrence wins (standard behavior)."""

    KEEP_INCOMING = "keep_incoming"
    """Incoming pinned entry displaces unpinned existing entry."""


def _classify_merge_action(
    existing_entry: t.Any,
    incoming_entry: t.Any,
) -> MergeAction:
    """Classify the merge conflict resolution action.

    Parameters
    ----------
    existing_entry : Any
        The entry already stored (first occurrence).
    incoming_entry : Any
        The duplicate entry being merged in.

    Examples
    --------
    Neither pinned — keep existing (first-occurrence-wins):

    >>> _classify_merge_action({"repo": "git+a"}, {"repo": "git+b"})
    <MergeAction.KEEP_EXISTING: 'keep_existing'>

    Incoming is pinned — incoming wins:

    >>> _classify_merge_action(
    ...     {"repo": "git+a"},
    ...     {"repo": "git+b", "options": {"pin": True}},
    ... )
    <MergeAction.KEEP_INCOMING: 'keep_incoming'>

    Existing is pinned — existing wins regardless:

    >>> _classify_merge_action(
    ...     {"repo": "git+a", "options": {"pin": True}},
    ...     {"repo": "git+b"},
    ... )
    <MergeAction.KEEP_EXISTING: 'keep_existing'>

    Both pinned — first-occurrence-wins:

    >>> _classify_merge_action(
    ...     {"repo": "git+a", "options": {"pin": True}},
    ...     {"repo": "git+b", "options": {"pin": True}},
    ... )
    <MergeAction.KEEP_EXISTING: 'keep_existing'>
    """
    existing_pinned = is_pinned_for_op(existing_entry, "merge")
    incoming_pinned = is_pinned_for_op(incoming_entry, "merge")
    if incoming_pinned and not existing_pinned:
        return MergeAction.KEEP_INCOMING
    return MergeAction.KEEP_EXISTING


def merge_duplicate_workspace_root_entries(
    label: str,
    occurrences: list[t.Any],
) -> tuple[t.Any, list[str], int]:
    """Merge duplicate entries for a single workspace root."""
    conflicts: list[str] = []
    change_count = max(len(occurrences) - 1, 0)

    if not occurrences:
        return {}, conflicts, change_count

    if not all(isinstance(entry, dict) for entry in occurrences):
        conflicts.append(
            (
                f"Workspace root '{label}' contains duplicate entries that are not "
                "mappings. Keeping the last occurrence."
            ),
        )
        return occurrences[-1], conflicts, change_count

    merged: dict[str, t.Any] = {}

    for entry in occurrences:
        assert isinstance(entry, dict)
        for repo_name, repo_config in entry.items():
            if repo_name not in merged:
                merged[repo_name] = copy.deepcopy(repo_config)
            elif merged[repo_name] != repo_config:
                action = _classify_merge_action(merged[repo_name], repo_config)
                if action == MergeAction.KEEP_INCOMING:
                    merged[repo_name] = copy.deepcopy(repo_config)
                    reason = get_pin_reason(repo_config)
                    suffix = f" ({reason})" if reason else ""
                    conflicts.append(
                        f"'{label}': pinned entry for '{repo_name}'"
                        f" displaced earlier definition{suffix}"
                    )
                else:  # KEEP_EXISTING
                    reason = get_pin_reason(merged[repo_name])
                    qualifier = (
                        "pinned "
                        if is_pinned_for_op(merged[repo_name], "merge")
                        else ""
                    )
                    suffix = f" ({reason})" if reason else ""
                    conflicts.append(
                        f"'{label}': keeping {qualifier}entry for '{repo_name}'{suffix}"
                    )

    return merged, conflicts, change_count


def merge_duplicate_workspace_roots(
    config_data: dict[str, t.Any],
    duplicate_roots: dict[str, list[t.Any]],
) -> tuple[dict[str, t.Any], list[str], int, list[tuple[str, int]]]:
    """Merge duplicate workspace root sections captured during load."""
    if not duplicate_roots:
        return copy.deepcopy(config_data), [], 0, []

    merged_config = copy.deepcopy(config_data)
    conflicts: list[str] = []
    change_count = 0
    details: list[tuple[str, int]] = []

    for label, occurrences in duplicate_roots.items():
        (
            merged_value,
            entry_conflicts,
            entry_changes,
        ) = merge_duplicate_workspace_root_entries(
            label,
            occurrences,
        )
        merged_config[label] = merged_value
        conflicts.extend(entry_conflicts)
        change_count += entry_changes
        details.append((label, len(occurrences)))

    return merged_config, conflicts, change_count, details


def canonicalize_workspace_path(
    label: str,
    *,
    cwd: pathlib.Path | None = None,
) -> pathlib.Path:
    """Convert a workspace root label to an absolute canonical path."""
    cwd = cwd or pathlib.Path.cwd()
    label_path = pathlib.Path(label)
    return expand_dir(label_path, cwd=cwd)


def workspace_root_label(
    workspace_path: pathlib.Path,
    *,
    cwd: pathlib.Path | None = None,
    home: pathlib.Path | None = None,
    preserve_cwd_label: bool = True,
) -> str:
    """Create a normalized label for a workspace root path."""
    cwd = cwd or pathlib.Path.cwd()
    home = home or pathlib.Path.home()

    if preserve_cwd_label and workspace_path == cwd:
        return "./"

    if workspace_path == home:
        return "~/"

    try:
        relative_to_home = workspace_path.relative_to(home)
        label = f"~/{relative_to_home.as_posix()}"
    except ValueError:
        label = workspace_path.as_posix()

    if label != "./" and not label.endswith("/"):
        label += "/"

    return label


def normalize_workspace_roots(
    config_data: dict[str, t.Any],
    *,
    cwd: pathlib.Path | None = None,
    home: pathlib.Path | None = None,
    preserve_cwd_label: bool = True,
) -> tuple[dict[str, t.Any], dict[pathlib.Path, str], list[str], int]:
    """Normalize workspace root labels and merge duplicate sections."""
    cwd = cwd or pathlib.Path.cwd()
    home = home or pathlib.Path.home()

    normalized: dict[str, t.Any] = {}
    path_to_label: dict[pathlib.Path, str] = {}
    conflicts: list[str] = []
    change_count = 0

    for label, value in config_data.items():
        canonical_path = canonicalize_workspace_path(label, cwd=cwd)
        normalized_label = path_to_label.get(canonical_path)

        if normalized_label is None:
            normalized_label = workspace_root_label(
                canonical_path,
                cwd=cwd,
                home=home,
                preserve_cwd_label=preserve_cwd_label,
            )
            path_to_label[canonical_path] = normalized_label

            if isinstance(value, dict):
                normalized[normalized_label] = copy.deepcopy(value)
            else:
                normalized[normalized_label] = value

            if normalized_label != label:
                change_count += 1
        else:
            change_count += 1
            existing_value = normalized.get(normalized_label)

            if isinstance(existing_value, dict) and isinstance(value, dict):
                for repo_name, repo_config in value.items():
                    if repo_name not in existing_value:
                        existing_value[repo_name] = copy.deepcopy(repo_config)
                        change_count += 1
                    elif existing_value[repo_name] != repo_config:
                        conflict_message = (
                            f"Workspace root '{label}' contains conflicting "
                            "definitions for repository '{repo}'. Keeping the existing "
                            "entry."
                        )
                        conflicts.append(
                            conflict_message.format(
                                label=normalized_label,
                                repo=repo_name,
                            ),
                        )
            elif existing_value != value:
                conflict_message = (
                    f"Workspace root '{label}' contains conflicting non-dictionary "
                    "values. Keeping the existing entry."
                )
                conflicts.append(conflict_message.format(label=normalized_label))

    return normalized, path_to_label, conflicts, change_count
