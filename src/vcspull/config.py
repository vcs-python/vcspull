"""Configuration functionality for vcspull."""

from __future__ import annotations

import collections
import contextlib
import copy
import dataclasses
import enum
import fnmatch
import glob
import itertools
import json
import logging
import os
import pathlib
import subprocess
import tempfile
import typing as t
from collections.abc import (
    Callable,
    Collection,
    Generator,
    Hashable,
    Iterable,
    Mapping,
    Sequence,
)

import yaml
from libvcs.cmd.git_filter import Combine, parse_filter
from libvcs.sync.git import GitRemote

from vcspull.validator import (
    alias_problem,
    is_valid_config,
    match_vcs_url,
    misplaced_conditions,
    validate_conditions,
    validate_legacy_options,
    validate_metadata,
    validate_repo_entry,
    validate_working_copy,
)

from . import exc
from ._internal import scopes
from ._internal.config_reader import (
    ConfigReader,
    DuplicateAwareConfigReader,
    config_format_from_path,
    kind_of,
    split_condition,
)
from ._internal.machine import Machine, read_machine
from ._internal.private_path import PrivatePath
from ._internal.yaml_comments import carry_comments
from .types import ConditionsDict, ConfigDict, WorktreeConfigDict
from .util import expand_user, get_config_dir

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

    Raises
    ------
    exc.UnknownHomeError
        When the path starts with ``~user`` and that user does not exist.
    """
    dir_ = expand_user(pathlib.Path(os.path.expandvars(str(dir_))))
    cwd = _resolve_cwd(cwd)

    if not dir_.is_absolute():
        dir_ = pathlib.Path(os.path.normpath(cwd / dir_))
    return dir_


HandleKind: t.TypeAlias = t.Literal["alias", "name"]
HandleNoticeKind: t.TypeAlias = t.Literal[
    "shared", "kept", "ignored", "lost", "dropped", "ungrouped"
]
ScopeLabel: t.TypeAlias = t.Literal["system", "user", "project", "explicit"]
# The names of ``--group``. Not any sequence, since a bare string is one.
GroupNames: t.TypeAlias = list[str] | tuple[str, ...]


def _dir_as_written(path: str | pathlib.Path, cwd: pathlib.Path) -> pathlib.Path:
    """Return *path* expanded, or as the file has it if its home is unknown.

    For commands that only show an entry, which an unknown user must not stop.

    Examples
    --------
    >>> _dir_as_written("~nosuchuser/code/", tmp_path)
    PosixPath('~nosuchuser/code')
    """
    path = pathlib.Path(path)
    with contextlib.suppress(exc.UnknownHomeError):
        path = expand_dir(path, cwd)
    return pathlib.Path(os.path.normpath(path))


def _unknown_home_in_entry(
    error: exc.UnknownHomeError,
    file: pathlib.Path,
    repo: ConfigDict | Mapping[str, object],
    field: str,
) -> exc.VCSPullError:
    """Return *error* with the file, the entry, and the field it came from."""
    return exc.VCSPullError(
        f"{PrivatePath(file)}: {repo['workspace_root']!r} -> {repo['name']!r} -> "
        f"{field}: {error}"
    )


def entry_directory(
    repo: ConfigDict | Mapping[str, object],
    cwd: pathlib.Path | Callable[[], pathlib.Path] = pathlib.Path.cwd,
    *,
    file: pathlib.Path | None = None,
) -> pathlib.Path:
    """Return the resolved checkout directory for an expanded entry.

    Parameters
    ----------
    repo : ConfigDict | Mapping[str, object]
        Expanded repository entry containing ``path``.
    cwd : pathlib.Path | Callable[[], pathlib.Path]
        Working directory used to expand relative paths.
    file : pathlib.Path, optional
        Configuration file that defines the entry. The error message names it, and
        its own condition counts.

    Returns
    -------
    pathlib.Path
        Normalized absolute checkout directory. An unknown home stays as written
        in an entry with conditions, whose user may exist only where it applies.

    Raises
    ------
    exc.VCSPullError
        When ``path`` of an entry without conditions is in the home of an unknown
        user.

    Examples
    --------
    >>> entry_directory({"path": "/w/x/../docs"}, pathlib.Path("/c"))
    PosixPath('/w/docs')
    >>> entry_directory({"path": "docs"}, pathlib.Path("/c"))
    PosixPath('/c/docs')
    >>> entry_directory({"path": "~nosuchuser/docs", "if": {"username": "bob"}})
    PosixPath('~nosuchuser/docs')
    """
    path = pathlib.Path(str(repo["path"]))
    try:
        path = expand_dir(path, cwd)
    except exc.UnknownHomeError as error:
        if conditions_of(repo):
            pass
        elif file is None:
            raise
        elif not _file_condition(file):
            raise _unknown_home_in_entry(error, file, repo, "path") from error
    return pathlib.Path(os.path.normpath(path))


def expand_single_entry(
    label: str,
    key: str,
    value: object,
    *,
    cwd: pathlib.Path,
) -> ConfigDict | None:
    """Expand one raw ``(label, key, value)`` repository entry, or return ``None``.

    Examples
    --------
    >>> repo = expand_single_entry(
    ...     "~/w/", "docs", "git+https://e.com/d.git", cwd=pathlib.Path("/")
    ... )
    >>> repo["name"] if repo else None
    'docs'
    >>> expand_single_entry("~/w/", "docs", 42, cwd=pathlib.Path("/")) is None
    True
    """
    if not isinstance(value, (str, pathlib.Path, Mapping)):
        return None
    try:
        return extract_repos({label: {key: value}}, cwd=cwd)[0]
    except (exc.VCSPullError, AssertionError, TypeError, ValueError, AttributeError):
        return None


def expand_config_path(path: pathlib.Path) -> pathlib.Path:
    """Return the *path* given to ``--file`` with ``$VAR`` and ``~`` expanded.

    A relative path stays relative, so messages show it as it was typed.

    Examples
    --------
    >>> with getfixture("monkeypatch").context() as patch:
    ...     patch.setenv("DOTFILES", "/dotfiles")
    ...     expand_config_path(pathlib.Path("$DOTFILES/vcspull.yaml"))
    PosixPath('/dotfiles/vcspull.yaml')
    >>> expand_config_path(pathlib.Path("vcspull.yaml"))
    PosixPath('vcspull.yaml')
    """
    return expand_user(pathlib.Path(os.path.expandvars(str(path))))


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
    path = expand_config_path(path)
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
        Mapping[_RepoKey, str | pathlib.Path | Mapping[_FieldKey, _FieldValue]] | None,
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
        if repos is None:
            # Nothing is left under the root, or all of it is commented out.
            continue
        if not isinstance(repos, Mapping):
            raise exc.VCSPullError(_shape_problem({directory: repos}))
        for repo, repo_data in repos.items():
            """
            repo_name: http://myrepo.com/repo.git

            to

            repo_name: { url: 'http://myrepo.com/repo.git' }

            also assures the repo is a :py:class:`dict`.
            """

            if isinstance(repo_data, Mapping):
                entry = copy.deepcopy(dict(repo_data))
            elif isinstance(repo_data, (str, pathlib.Path)):
                entry = {"url": str(repo_data)}
            else:
                raise exc.VCSPullError(_shape_problem({directory: {repo: repo_data}}))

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

            if conf.get("alias") == conf["name"]:
                conf.pop("alias", None)

            if "workspace_root" not in conf:
                conf["workspace_root"] = str(directory)

            if "path" not in conf:
                conf["path"] = expand_dir(
                    pathlib.Path(expand_dir(pathlib.Path(directory), cwd=cwd))
                    / conf["name"],
                    cwd,
                )
            else:
                # An unknown ``~user`` stays as written: commands that only read
                # the entry still work, and the others name it in their error.
                conf["path"] = pathlib.Path(conf["path"])
                with contextlib.suppress(exc.UnknownHomeError):
                    path = expand_user(conf["path"])
                    if not path.is_absolute():
                        path = pathlib.Path(os.path.normpath(_resolve_cwd(cwd) / path))
                    conf["path"] = path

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
    """Return configs of ``.vcspull.{yaml,yml,json}`` in user's home directory.

    The returned path preserves the logical home entry name so callers
    keep the config type implied by ``.yaml`` or ``.json`` even when the
    file is a symlink.

    Parameters
    ----------
    filetype : list of str, optional
        File types to search for (default ``["json", "yaml"]``); ``yaml`` stands
        for both of its suffixes
    home : pathlib.Path, optional
        Home directory to search (default ``Path("~")``)

    Returns
    -------
    list of pathlib.Path
        Absolute paths to discovered config files

    Raises
    ------
    vcspull.exc.MultipleConfigError
        When more than one of these files exists.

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
    home_dir = home if home is not None else pathlib.Path("~")
    candidates = [
        normalize_config_file_path(home_dir / name)
        for name in scopes.PROJECT_FILENAMES
        if ("json" if name.endswith(".json") else "yaml") in filetype
    ]
    configs = [path for path in candidates if path.exists()]
    if len(configs) > 1:
        names = " and ".join(str(PrivatePath(path)) for path in configs)
        msg = f"found both {names}; merge them into one, or pass one with --file"
        raise exc.MultipleConfigError(msg)
    return configs


def find_default_config_file(cwd: pathlib.Path | None) -> pathlib.Path | None:
    """Return the file that a command edits if ``--file`` names none.

    That is the home file, else the project file in *cwd*, else the only file in the
    user's config directory. ``import`` passes no *cwd*, as it leaves projects alone.

    Raises
    ------
    vcspull.exc.MultipleConfigError
        When there is no telling which of several files is meant.

    Examples
    --------
    >>> with getfixture("monkeypatch").context() as patch:
    ...     patch.setenv("HOME", str(tmp_path / "home"))
    ...     patch.setenv("VCSPULL_CONFIGDIR", str(tmp_path))
    ...     (tmp_path / "work.yaml").touch()
    ...     print(find_default_config_file(tmp_path).name)
    ...     (tmp_path / ".vcspull.yml").touch()
    ...     print(find_default_config_file(tmp_path).name)
    work.yaml
    .vcspull.yml
    """
    if home_files := find_home_config_files():
        return home_files[0]
    if cwd is not None and (project_files := scopes.project_files_in(cwd)):
        return project_files[0]
    # A link to a file that does not exist yet says where to create it.
    if expand_user((cwd or pathlib.Path("~")) / ".vcspull.yaml").is_symlink():
        return None
    files = scopes.user_dir_files()
    if len(files) > 1:
        names = ", ".join(str(PrivatePath(path)) for path in files)
        msg = f"found several config files; pass one with --file: {names}"
        raise exc.MultipleConfigError(msg)
    return files[0] if files else None


def no_config_file_message() -> str:
    """Return what to say if :func:`find_default_config_file` finds nothing.

    Examples
    --------
    >>> with getfixture("monkeypatch").context() as patch:
    ...     patch.setenv("VCSPULL_CONFIGDIR", str(tmp_path))
    ...     no_config_file_message().partition(", or in ")[0]
    'No configuration file found at ~/.vcspull.yaml or ./.vcspull.yaml'
    """
    return (
        "No configuration file found at ~/.vcspull.yaml or ./.vcspull.yaml, or in "
        f"{PrivatePath(scopes.user_dir())}/. Name one with --file."
    )


def find_config_files(
    path: list[pathlib.Path] | pathlib.Path | None = None,
    match: list[str] | str | None = None,
    filetype: t.Literal["json", "yaml", "yml", "*"]
    | list[t.Literal["json", "yaml", "yml", "*"]]
    | None = None,
    include_home: bool = False,
) -> list[pathlib.Path]:
    """Return the configuration files in a directory, not in its subfolders.

    :func:`load_scoped_configs` finds and loads what the CLI does, project files
    included.

    Parameters
    ----------
    path : list
        Directories to search; by default the one that holds the user's files.
    match : list
        Globs for the file name without its suffix, such as ``work*``.
    filetype : list
        Suffixes to search for, without the dot.
    include_home : bool
        Add the home file, such as ``~/.vcspull.yaml``. It comes last, as
        :func:`load_configs` lets a later file win.

    Raises
    ------
    vcspull.exc.MultipleConfigError
        When ``include_home`` is ``True`` and both ``~/.vcspull.yaml`` and
        ``~/.vcspull.json`` exist.

    Returns
    -------
    list of pathlib.Path
        Paths to discovered config files. Those of one directory are sorted by name, so
        that :func:`load_configs` lets the last of them win, like every command does.
    """
    if filetype is None:
        filetype = ["json", "yaml", "yml"]
    if match is None:
        match = ["*"]
    if path is None:
        path = get_config_dir()
    names = [match] if isinstance(match, str) else match
    suffixes = [filetype] if isinstance(filetype, str) else filetype

    config_files: list[pathlib.Path] = []
    for directory in path if isinstance(path, list) else [path]:
        found = {
            file
            for name in names
            for suffix in suffixes
            for file in directory.expanduser().glob(f"{name}.{suffix}")
        }
        config_files.extend(sorted(found))

    if include_home is True:
        config_files.extend(find_home_config_files())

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
    scope_labels: Mapping[pathlib.Path, str] | None = None,
    report: bool = True,
    terms: Sequence[str] = (),
    groups: GroupNames = (),
    narrow: Callable[[list[ConfigDict]], list[ConfigDict]] | None = None,
    notices_out: list[HandleNotice] | None = None,
    machine: Machine | None = None,
) -> list[ConfigDict]:
    """Return repos from a list of files, nearest file winning.

    *files* are ordered weakest to strongest. Repositories with distinct
    destinations all contribute, even when a name repeats. When two files
    configure the same destination (same parent directory and name), the
    stronger file's entry replaces the weaker one whole, with two exceptions: it
    inherits ``groups`` it does not state, and a project file never removes a
    group, nor an alias declared outside the project scope.

    Parameters
    ----------
    files : list of pathlib.Path
        Configuration files, weakest first.
    cwd : pathlib.Path | Callable[[], pathlib.Path]
        Directory relative workspace roots resolve against.
    merge_duplicates : bool
        Merge duplicate workspace roots within a single file.
    warn_legacy_options : bool
        Warn about entries still using top-level ``rev``/``shallow``/``depth``.
    gate : ConfigGate, optional
        Consulted with each file and the destinations it resolves to before the
        file contributes. Returning ``False`` skips the file.
    scope_labels : Mapping[pathlib.Path, str], optional
        Scope name (``system``, ``user``, ``project``, ``explicit``) per file.
    report : bool
        Emit merge, legacy-option, and handle warnings. Set ``False`` when
        writing machine-readable JSON or NDJSON streams to ``stdout``.
    terms : Sequence[str]
        Command-line terms used to decide whether handle warnings are due.
    groups : GroupNames
        Groups to warn about when a stronger file took an entry out of one.
    narrow : Callable, optional
        Returns the entries that the other options of the command leave, such as
        ``--workspace``. A handle counts as shared only among those.
    notices_out : list of HandleNotice, optional
        Receives every handle notice produced by the merge.
    machine : Machine, optional
        Facts to check ``if:`` against. Defaults to the current machine, read
        once and only if an entry has conditions.

    Returns
    -------
    list of ConfigDict
        Expanded configuration entries. One with a ``skip_reason`` does not
        apply on *machine*, and the CLI does not sync it.

    Raises
    ------
    exc.VCSPullError
        When a configuration file is invalid.
    """
    result = _merge_files(
        files,
        cwd,
        merge_duplicates=merge_duplicates,
        warn_legacy_options=warn_legacy_options,
        gate=gate,
        scope_labels=scope_labels,
        report=report,
        check_conditions=True,
        machine=machine,
        narrow=narrow,
    )
    if report:
        _emit_handle_notices(result.notices, terms)
        _warn_lost_groups(result.notices, groups)
        _warn_skipped_groups(result.entries.values(), groups)
    if notices_out is not None:
        notices_out.extend(result.notices)
    return list(result.entries.values())


@dataclasses.dataclass(frozen=True)
class Holder:
    """One repository entry holding a handle through its ``name`` or ``alias``.

    Attributes
    ----------
    checkout : pathlib.Path
        Resolved checkout directory of the entry.
    kind : HandleKind
        Whether the entry holds the handle via ``"alias"`` or ``"name"``.
    file : pathlib.Path
        Configuration file defining the entry.
    scope : ScopeLabel | None
        Configuration scope tier of ``file``, or ``None`` when unscoped.
    root : str | None
        Workspace root label as written in ``file``.
    entry : str | None
        Resolved repository name or workspace mapping key.

    Examples
    --------
    >>> holder = Holder(
    ...     pathlib.Path("/r/docs"), "alias", pathlib.Path("/c/a.yaml"), "user"
    ... )
    >>> print(holder)
    '/r/docs' (alias, /c/a.yaml (user scope))
    """

    checkout: pathlib.Path
    kind: HandleKind
    file: pathlib.Path
    scope: ScopeLabel | None
    root: str | None = None
    entry: str | None = None

    def __str__(self) -> str:
        """Return ``'<checkout>' (<alias|name>, <file> (<scope> scope))``."""
        return (
            f"'{PrivatePath(self.checkout)}' "
            f"({self.kind}, {_describe_file(self.file, self.scope)})"
        )

    def detailed(self) -> str:
        """Return the holder with its workspace root and entry key.

        Examples
        --------
        >>> holder = Holder(
        ...     pathlib.Path("/r/docs"), "alias", pathlib.Path("/c/a.yaml"), "user",
        ...     root="~/r/", entry="docs",
        ... )
        >>> holder.detailed()
        "'/r/docs' (alias, entry 'docs' under '~/r/', /c/a.yaml (user scope))"
        """
        if self.entry is None or self.root is None:
            return str(self)
        return (
            f"'{PrivatePath(self.checkout)}' ({self.kind}, entry '{self.entry}' "
            f"under '{self.root}', {_describe_file(self.file, self.scope)})"
        )


def holder_lines(holders: Iterable[Holder]) -> list[str]:
    """Return one line per holder, naming the entry when a directory repeats.

    Examples
    --------
    >>> a = Holder(
    ...     pathlib.Path("/r/docs"), "alias", pathlib.Path("/c.yaml"), "user",
    ...     "~/r/", "docs",
    ... )
    >>> b = dataclasses.replace(a, entry="docs2")
    >>> holder_lines([a, b])
    ["'/r/docs' (alias, entry 'docs' under '~/r/', /c.yaml (user scope))",
     "'/r/docs' (alias, entry 'docs2' under '~/r/', /c.yaml (user scope))"]
    >>> holder_lines([a, dataclasses.replace(a, checkout=pathlib.Path("/r/x"))])
    ["'/r/docs' (alias, /c.yaml (user scope))", "'/r/x' (alias, /c.yaml (user scope))"]
    """
    held = list(holders)
    counts = collections.Counter(holder.checkout for holder in held)
    repeated = {checkout for checkout, count in counts.items() if count > 1}
    return [
        holder.detailed() if holder.checkout in repeated else str(holder)
        for holder in held
    ]


def _warning_layout(first: str, holders: Iterable[Holder], last: str) -> str:
    """Format a handle warning with event, indented holders, and next step."""
    lines = "\n".join(f"    {line}" for line in holder_lines(holders))
    return f"{first}\n{lines}\n{last}"


def _describe_file(file: pathlib.Path, scope: str | None) -> str:
    """Return *file* formatted with its scope label."""
    where = str(PrivatePath(file))
    return f"{where} ({scope} scope)" if scope else where


_HANDLE_REMEDY_PROJECT = "pass --no-project to ignore project configs"
_HANDLE_REMEDY_ALIAS = "rename one alias"
_HANDLE_REMEDY_ONE_ALIAS = "rename the alias"
_HANDLE_POINTER = "see 'vcspull config ls'"


def _handle_remedy(
    holders: Iterable[Holder | None],
    *,
    shared: bool = False,
    pointer: str = _HANDLE_POINTER,
) -> str:
    """Return the remediation line for a handle notice, with audit pointer."""
    held = [holder for holder in holders if holder is not None]
    if any(holder.scope == "project" for holder in held):
        action = _HANDLE_REMEDY_PROJECT
    else:
        aliases = sum(1 for holder in held if holder.kind == "alias")
        action = _HANDLE_REMEDY_ONE_ALIAS if aliases == 1 else _HANDLE_REMEDY_ALIAS
        if shared:
            action = f"{action} to make the handle select one entry"
    return f"{action} ({pointer})"


_Term = t.TypeVar("_Term")

_SELECTION = "\x00selection\x00"
_SELECTION_NO_TERM = "a term naming it selects all of them"


def _match_handle_glob(term: str, kind: HandleKind, value: str) -> bool:
    """Match *term* against *value*: case-sensitive for aliases, fnmatch for names."""
    if kind == "alias":
        return fnmatch.fnmatchcase(value, term)
    return fnmatch.fnmatch(value, term)


@dataclasses.dataclass(frozen=True)
class HandleNotice:
    """A notice about shared, kept, ignored, lost, or dropped handles.

    Attributes
    ----------
    kind : HandleNoticeKind
        Notice category: ``"shared"``, ``"kept"``, ``"ignored"``, ``"lost"``,
        or ``"dropped"``; or ``"ungrouped"``, whose handles are group names.
    summary : str
        Concise summary line printed by ``vcspull config ls``.
    handles : frozenset[str]
        Handles affected by this notice.
    message : str
        Formatted warning message without a specific command-line term.
    holders : tuple[Holder, ...]
        Entries and configuration files involved.
    template : str
        Message template with selection placeholder for shared-handle warnings.
    aliases : tuple[tuple[str, str], ...]
        ``(alias, entry_name)`` pairs used to test whether a term makes this
        warning due.
    """

    kind: HandleNoticeKind
    summary: str
    handles: frozenset[str]
    message: str
    holders: tuple[Holder, ...] = ()
    template: str = ""
    aliases: tuple[tuple[str, str], ...] = ()

    def due_terms(
        self,
        terms: Sequence[_Term],
        matches: Callable[[_Term, HandleKind, str], bool],
    ) -> list[_Term]:
        """Return terms matching an affected alias and not its entry's name.

        Examples
        --------
        >>> notice = HandleNotice(
        ...     "lost", "alias 'x' lost", frozenset({"x"}), "m",
        ...     aliases=(("x", "docs"),),
        ... )
        >>> notice.due_terms(["x", "docs", "x"], lambda t, _k, v: t == v)
        ['x']
        """
        due: list[_Term] = []
        for term in terms:
            if term in due:
                continue
            if any(
                matches(term, "alias", alias) and not matches(term, "name", name)
                for alias, name in self.aliases
            ):
                due.append(term)
        return due

    def due_for(self, terms: Sequence[str]) -> list[str]:
        """Return glob terms that match an alias and not its entry's own name.

        Examples
        --------
        >>> notice = HandleNotice(
        ...     "lost", "alias 'x' lost", frozenset({"x"}), "m",
        ...     aliases=(("x", "docs"),),
        ... )
        >>> notice.due_for(["x", "docs", "*", "other", "x"])
        ['x']
        """
        return self.due_terms(terms, _match_handle_glob)

    def message_for(
        self,
        terms: Sequence[str] = (),
        *,
        selection: str | None = None,
    ) -> str:
        r"""Format the warning message for the matched *terms*.

        Examples
        --------
        >>> notice = HandleNotice(
        ...     "shared", "handle 'lt-docs'", frozenset({"lt-docs"}), "m",
        ...     template=f"handle 'lt-docs' is shared; {_SELECTION}:\n    A\nfix",
        ... )
        >>> print(notice.message_for())
        handle 'lt-docs' is shared; a term naming it selects all of them:
            A
        fix
        >>> notice.message_for(["lt-docs"])
        "handle 'lt-docs' is shared; the term 'lt-docs' selects all of them:..."
        >>> notice.message_for(["lt-*"])
        "...the term 'lt-*' matched the handle and selects all of them:..."
        >>> notice.message_for(selection="custom match")
        "handle 'lt-docs' is shared; custom match:..."
        """
        if not self.template:
            return self.message
        if selection is not None:
            resolved = selection
        elif not terms:
            resolved = _SELECTION_NO_TERM
        else:
            quoted = ", ".join(f"'{term}'" for term in terms)
            plural = len(terms) != 1
            noun = "terms" if plural else "term"
            if not plural and terms[0] in self.handles:
                resolved = f"the term {quoted} selects all of them"
            else:
                resolved = (
                    f"the {noun} {quoted} matched the handle "
                    f"and {'select' if plural else 'selects'} all of them"
                )
        return self.template.replace(_SELECTION, resolved)


class _Definition(t.NamedTuple):
    """One file's definition of an entry, and where its alias comes from.

    Attributes
    ----------
    repo : ConfigDict
        The expanded entry.
    file : pathlib.Path
        The file that defines it.
    alias_file : pathlib.Path | None
        The file its alias comes from, or ``None`` without an alias.
    """

    repo: ConfigDict
    file: pathlib.Path
    alias_file: pathlib.Path | None


@dataclasses.dataclass
class _Merged:
    """Outcome of :func:`_merge_files`.

    Attributes
    ----------
    entries : dict[pathlib.Path, ConfigDict]
        Effective expanded entries keyed by merge identity.
    origins : dict[pathlib.Path, pathlib.Path]
        Winning configuration file per merge identity.
    alias_origins : dict[pathlib.Path, pathlib.Path]
        Configuration file holding the effective ``alias`` per merge identity.
    notices : list[HandleNotice]
        Handle notices accumulated across the merge.
    fallbacks : dict[pathlib.Path, list[_Definition]]
        Weaker definitions per merge identity that apply where the ``if:`` of a
        stronger one is not met.
    """

    entries: dict[pathlib.Path, ConfigDict]
    origins: dict[pathlib.Path, pathlib.Path]
    alias_origins: dict[pathlib.Path, pathlib.Path]
    notices: list[HandleNotice]
    fallbacks: dict[pathlib.Path, list[_Definition]]


def _emit_handle_notices(
    notices: Sequence[HandleNotice],
    terms: Sequence[str],
) -> None:
    """Log each handle warning made due by *terms*, at most once per handle."""
    for notice in notices:
        matching = notice.due_for(terms)
        if matching:
            log.warning("%s", notice.message_for(matching))


def _syntax_problem(error: yaml.YAMLError | json.JSONDecodeError) -> str:
    r"""Return where parsing a file failed, and why.

    Examples
    --------
    >>> try:
    ...     _ = yaml.safe_load("~/code/:\n  flask: *\n")
    ... except yaml.YAMLError as error:
    ...     print(_syntax_problem(error))
    invalid YAML at line 2, column 11: expected alphabetic or numeric character, ...
          flask: *
                  ^
    """
    if isinstance(error, json.JSONDecodeError):
        return f"invalid JSON: {error}"
    if not isinstance(error, yaml.MarkedYAMLError) or error.problem_mark is None:
        return f"invalid YAML: {error}"
    mark = error.problem_mark
    return (
        f"invalid YAML at line {mark.line + 1}, column {mark.column + 1}: "
        f"{error.problem}\n{mark.get_snippet()}"
    )


def read_config(
    file: pathlib.Path,
    *,
    text: str | None = None,
    missing_ok: bool = False,
) -> DuplicateAwareConfigReader:
    r"""Return the parsed *file*, or raise with the reason it cannot be used.

    *text* is what the file is about to hold, if that is not what it holds now.
    With *missing_ok*, a file that does not exist reads as an empty one if its folder
    does, for the commands that can create it.

    Raises
    ------
    exc.VCSPullError
        When *file* is not a readable YAML or JSON file with a mapping at the top, or
        the ``if:`` there is invalid. The message names the file and the reason.

    Examples
    --------
    >>> config_file = tmp_path / "repos.yaml"
    >>> read_config(config_file, missing_ok=True).content
    {}
    >>> _ = config_file.write_text("- flask\n", encoding="utf-8")
    >>> read_config(config_file)
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: .../repos.yaml: expected workspace roots such as
    '~/code/' at the top, not a list
    >>> read_config(tmp_path / "repos.txt", missing_ok=True)
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: .../repos.txt: expected a .yaml, .yml, or .json file
    """
    fmt = config_format_from_path(file)
    cause: Exception | None = None
    if fmt is None:
        problem = "expected a .yaml, .yml, or .json file"
    else:
        try:
            content = file.read_text(encoding="utf-8") if text is None else text
            reader = DuplicateAwareConfigReader.from_text(content, fmt)
            if "if" in reader.condition:
                validate_conditions(reader.condition["if"])
        except exc.VCSPullError as error:
            cause, problem = error, str(error)
        except (yaml.YAMLError, json.JSONDecodeError) as error:
            cause, problem = error, _syntax_problem(error)
        except UnicodeDecodeError as error:
            cause, problem = error, "not UTF-8 text"
        except RecursionError as error:
            cause, problem = error, "nested too deeply"
        except TypeError as error:
            cause, problem = error, str(error)
        except ValueError as error:
            cause, problem = error, "invalid JSON: a number is too long"
        except OSError as error:
            cause, problem = error, error.strerror or str(error)
            if missing_ok and isinstance(error, FileNotFoundError):
                if file.parent.is_dir():
                    return DuplicateAwareConfigReader({})
                problem = f"the folder {PrivatePath(file.parent)} does not exist"
        else:
            return reader
    msg = f"{PrivatePath(file)}: {problem}"
    raise exc.VCSPullError(msg) from cause


@contextlib.contextmanager
def writing_config(file: pathlib.Path) -> Generator[None, None, None]:
    """Raise a failure to save *file* as an error that names it and the reason.

    Examples
    --------
    >>> config_file = tmp_path / "missing" / "repos.yaml"
    >>> with writing_config(config_file):
    ...     save_config(config_file, {})
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: .../missing/repos.yaml: could not be saved: No such
    file or directory
    """
    try:
        yield
    except OSError as error:
        msg = f"{PrivatePath(file)}: could not be saved: {error.strerror or error}"
        raise exc.VCSPullError(msg) from error


_REPEATED_KEY_MSG = "%s: %s is repeated; only its last value is used"


def warn_repeated_keys(file: pathlib.Path) -> None:
    r"""Log every key that *file* repeats, for commands that rewrite it.

    A rewrite keeps the last value and deletes the others, so call this before
    saving. A file that cannot be read is left to the caller to report.

    Examples
    --------
    >>> config_file = tmp_path / "repeated.yaml"
    >>> _ = config_file.write_text("~/a/:\n  x: u\n  x: v\n", encoding="utf-8")
    >>> warn_repeated_keys(config_file)
    """
    try:
        repeated_keys = DuplicateAwareConfigReader.from_file(file).repeated_keys
    except (OSError, TypeError, ValueError, NotImplementedError, yaml.YAMLError):
        return
    for location in repeated_keys:
        log.warning(_REPEATED_KEY_MSG, PrivatePath(file), location)


def _write_yaml(file: pathlib.Path, content: str) -> None:
    r"""Replace the *content* of a YAML *file*, and keep the comments in it.

    Examples
    --------
    >>> config_file = tmp_path / "commented.yaml"
    >>> _ = config_file.write_text("~/a:\n  # mine\n  x: u\n", encoding="utf-8")
    >>> _write_yaml(config_file, "~/a/:\n  x:\n    repo: u\n")
    >>> print(config_file.read_text(encoding="utf-8"), end="")
    ~/a/:
      # mine
      x:
        repo: u
    """

    def root(label: str) -> str:
        try:
            return str(canonicalize_workspace_path(label))
        except (OSError, RuntimeError, ValueError, exc.VCSPullError):
            return label

    lost: list[str] = []
    # The file may be new, or not hold YAML yet.
    with contextlib.suppress(OSError, ValueError, yaml.YAMLError):
        old = file.read_text(encoding="utf-8")
        content, lost = carry_comments(old, content, root=root)
    if lost:
        log.warning(
            "Saving %s deletes %s on what is no longer in it: %s",
            PrivatePath(file),
            "a comment" if len(lost) == 1 else f"{len(lost)} lines of comments",
            " ".join(lost),
        )
    _atomic_write(file, content)


def _check_labels_are_text(
    file: pathlib.Path,
    sections: Iterable[tuple[object, object]],
    text: str | None = None,
) -> None:
    r"""Raise if YAML reads a root or a repository name of *file* as something else.

    *text* is what the file is about to hold, if that is not what it holds now.

    Examples
    --------
    >>> _check_labels_are_text(
    ...     pathlib.Path("/repos.yaml"), [(True, {"flask": "u"})], "on:\n  flask: u\n"
    ... )
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: /repos.yaml: the workspace root on line 1 is not read
    as text; write it as 'on'
    >>> _check_labels_are_text(
    ...     pathlib.Path("/repos.yaml"), [("~/c", {2048: "u"})], "~/c:\n  2048: u\n"
    ... )
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: /repos.yaml: the repository name on line 2 is not read
    as text; write it as '2048'
    """
    misread_names = [
        name
        for root, section in sections
        for name in (root, *(section if isinstance(section, dict) else ()))
        if not isinstance(name, str)
    ]
    if not misread_names:
        return
    content = file.read_text(encoding="utf-8") if text is None else text
    if misread := DuplicateAwareConfigReader.misread_label(content):
        msg = (
            f"{PrivatePath(file)}: the {misread.kind} on line {misread.line} is not "
            f"read as text; write it as {misread.text!r}"
        )
        raise exc.VCSPullError(msg)
    msg = f"{PrivatePath(file)}: {misread_names[0]!r} is not text; put it in quotes"
    raise exc.VCSPullError(msg)


def check_workspace_roots(
    file: pathlib.Path,
    sections: Sequence[tuple[str, object]],
    *,
    cwd: pathlib.Path,
) -> None:
    """Raise if a command must not write to *file* because of a workspace root.

    That is a condition in the place of one, a root or a repository name that is not
    text, or a root in the home of an unknown user. *sections* are the pairs at the
    top of the file, with any repeated root in it as often as the file has it.

    Examples
    --------
    >>> check_workspace_roots(
    ...     pathlib.Path("/repos.yaml"), [("~nosuchuser/c", {})], cwd=pathlib.Path("/")
    ... )
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: /repos.yaml: no home directory for '~nosuchuser/c'
    """
    if problem := misplaced_conditions(sections):
        misplaced_message = f"{PrivatePath(file)}: {problem}"
        raise exc.VCSPullError(misplaced_message)
    _check_labels_are_text(file, sections)
    for label, _section in sections:
        try:
            canonicalize_workspace_path(label, cwd=cwd)
        except exc.UnknownHomeError as error:
            msg = f"{PrivatePath(file)}: {error}"
            raise exc.VCSPullError(msg) from error


def root_entries(file: pathlib.Path, label: str, section: object) -> dict[str, object]:
    """Return the repositories that the workspace root *label* of *file* holds.

    Examples
    --------
    >>> root_entries(pathlib.Path("/repos.yaml"), "/code/", None)
    {}
    >>> root_entries(pathlib.Path("/repos.yaml"), "/code/", ["flask"])
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: /repos.yaml: '/code/': expected repositories by name,
    not a list
    """
    if section is None:
        return {}
    if not isinstance(section, dict):
        msg = (
            f"{PrivatePath(file)}: {label!r}: expected repositories by name, not "
            f"{kind_of(section)}"
        )
        raise exc.VCSPullError(msg)
    entries: dict[str, object] = section
    return entries


def check_target_sections(
    file: pathlib.Path,
    sections: Iterable[tuple[str, object]],
    workspaces: Collection[pathlib.Path],
    *,
    cwd: pathlib.Path,
) -> None:
    """Raise if *file* cannot take a repository under one of the *workspaces*.

    *sections* are the pairs at the top of the file, checked with
    :func:`check_workspace_roots` before.

    Examples
    --------
    >>> code = pathlib.Path("/code")
    >>> sections = [("/code/", ["flask"]), ("/study/", None)]
    >>> check_target_sections(
    ...     pathlib.Path("/repos.yaml"), sections, {pathlib.Path("/study")}, cwd=code
    ... )
    >>> check_target_sections(pathlib.Path("/repos.yaml"), sections, {code}, cwd=code)
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: /repos.yaml: '/code/': expected repositories by name,
    not a list
    """
    for label, section in sections:
        if canonicalize_workspace_path(label, cwd=cwd) in workspaces:
            root_entries(file, label, section)


def _shape_problem(config: Mapping[str, object]) -> str:
    """Return what is wrong with a *config* that is no mapping of roots to entries.

    Examples
    --------
    >>> _shape_problem({"~/code/": {"groups": ["web"]}})
    "'~/code/' -> 'groups': groups go on each entry, next to 'repo'"
    >>> _shape_problem({"~/code/": {"flask": {"groups": ["web"]}}})
    "'~/code/' -> 'flask': expected a 'repo' key next to 'groups'"
    >>> flask = "git+https://github.com/pallets/flask.git"
    >>> _shape_problem({"~/a/": {"flask": flask}, "~/b/": {"groups": ["web"]}})
    "'~/b/' -> 'groups': groups go on each entry, next to 'repo'"

    Without a misplaced ``groups``, the message does not mention them:

    >>> _shape_problem({"groups": {"flask": flask}, "~/code/": ["flask"]})
    "'~/code/': expected repositories by name, not a list"
    >>> _shape_problem({"~/code/": {"flask": {"rev": "main"}}})
    "'~/code/' -> 'flask': expected a 'repo' key"
    >>> _shape_problem({"~/code/": {"flask": 3}})
    "'~/code/' -> 'flask': expected a URL or an entry with 'repo', not a single value"
    """
    advice = "groups go on each entry, next to 'repo'"
    for root, entries in config.items():
        if root == "groups" and not is_valid_config({root: entries}):
            return f"'groups': {advice}"
        if not isinstance(entries, dict):
            kind = kind_of(entries)
            return f"{root!r}: expected repositories by name, not {kind}"
        for name, entry in entries.items():
            if is_valid_config({root: {name: entry}}):
                continue
            if name == "groups":
                return f"{root!r} -> 'groups': {advice}"
            place = f"{root!r} -> {name!r}: expected a"
            if isinstance(entry, dict):
                beside = " next to 'groups'" if "groups" in entry else ""
                return f"{place} 'repo' key{beside}"
            return f"{place} URL or an entry with 'repo', not {kind_of(entry)}"
    return "expected workspace mappings with repository URLs or entries"


def _load_file_repos(
    file: pathlib.Path,
    cwd: pathlib.Path,
    *,
    merge_duplicates: bool,
    warn_legacy_options: bool,
    warn: Callable[..., None],
    info: Callable[..., None],
    text: str | None = None,
    notices: list[HandleNotice] | None = None,
    scope: ScopeLabel | None = None,
) -> list[ConfigDict]:
    """Read one config file (or *text* override) and expand its entries."""
    reader = read_config(file, text=text)
    config_content = reader.content
    duplicate_roots = reader.duplicate_sections
    if text is None:
        for location in reader.repeated_keys:
            warn(_REPEATED_KEY_MSG, PrivatePath(file), location)
    _check_labels_are_text(file, reader.top_level_items, text)

    if duplicate_roots:
        for root_label, occurrence in reader.top_level_items:
            if root_label not in duplicate_roots or not isinstance(occurrence, dict):
                continue
            section = {root_label: occurrence}
            if not is_valid_config(section):
                problem = misplaced_conditions(section.items()) or _shape_problem(
                    section
                )
                invalid_message = f"{PrivatePath(file)}: {problem}"
                raise exc.VCSPullError(invalid_message)
            try:
                extract_repos(section, cwd=cwd)
            except exc.VCSPullError as error:
                location_message = f"{PrivatePath(file)}: {error}"
                raise exc.VCSPullError(location_message) from error

    if merge_duplicates:
        (
            config_content,
            merge_conflicts,
            _merge_change_count,
            merge_details,
        ) = merge_duplicate_workspace_roots(config_content, duplicate_roots)

        for conflict in merge_conflicts:
            warn("%s: %s", PrivatePath(file), conflict)

        for root_label, occurrence_count in merge_details:
            duplicate_count = max(occurrence_count - 1, 0)
            if duplicate_count == 0:
                continue
            plural = "entry" if duplicate_count == 1 else "entries"
            info(
                "%s: merged %d duplicate %s for workspace root '%s'",
                PrivatePath(file),
                duplicate_count,
                plural,
                root_label,
            )
    elif duplicate_roots:
        duplicate_list = ", ".join(sorted(duplicate_roots.keys()))
        warn(
            "%s: duplicate workspace roots detected (%s); keeping last occurrences",
            file,
            duplicate_list,
        )

    if warn_legacy_options:
        legacy_entries = detect_legacy_repo_options(config_content)
        if legacy_entries:
            warn(
                "%s: legacy option locations are deprecated; move targets to "
                "working_copy and backend options to git/hg/svn "
                "(run 'vcspull migrate --write'). Affected: %s",
                PrivatePath(file),
                _preview_entries(legacy_entries),
                extra={
                    "vcspull_config_path": str(file),
                    "vcspull_legacy_count": len(legacy_entries),
                },
            )
        commands = [
            (label, name)
            for label, repos in config_content.items()
            if isinstance(repos, dict)
            for name, entry in repos.items()
            if isinstance(entry, dict) and entry.get("shell_command_after")
        ]
        if commands:
            warn(
                "%s: shell_command_after is deprecated, because vcspull never runs "
                "it. Affected: %s",
                PrivatePath(file),
                _preview_entries(commands),
            )

    if problem := misplaced_conditions(config_content.items()):
        misplaced_message = f"{PrivatePath(file)}: {problem}"
        raise exc.VCSPullError(misplaced_message)
    if not is_valid_config(config_content):
        invalid_message = f"{PrivatePath(file)}: {_shape_problem(config_content)}"
        raise exc.VCSPullError(invalid_message)
    try:
        repos = extract_repos(config_content, cwd=cwd)
    except exc.VCSPullError as error:
        location_message = f"{PrivatePath(file)}: {error}"
        raise exc.VCSPullError(location_message) from error
    if reader.condition:
        for repo in repos:
            repo["file_if"] = reader.condition["if"]
    if notices is not None and merge_duplicates:
        for root_label, occurrences in duplicate_roots.items():
            for key, kept, dropped in duplicate_alias_drops(occurrences):
                notices.append(
                    _dropped_notice(root_label, key, kept, dropped, file, scope, cwd)
                )
    return repos


def _dropped_notice(
    label: str,
    key: str,
    kept: object,
    dropped: Mapping[str, object],
    file: pathlib.Path,
    scope: ScopeLabel | None,
    cwd: pathlib.Path,
) -> HandleNotice:
    """Return the ``dropped`` notice for an alias discarded in a repeated section."""
    repo = expand_single_entry(label, key, kept, cwd=cwd)
    name = repo["name"] if repo is not None else key
    where = (
        entry_directory(repo, cwd, file=file)
        if repo is not None
        else pathlib.Path(label) / key
    )
    dropped_alias = str(dropped["alias"])
    kept_raw = kept.get("alias") if isinstance(kept, Mapping) else None
    kept_alias = kept_raw if isinstance(kept_raw, str) and kept_raw != name else None
    outcome = f"alias '{kept_alias}' kept" if kept_alias else "no alias kept"
    holder = Holder(where, "alias" if kept_alias else "name", file, scope)
    return HandleNotice(
        "dropped",
        f"alias '{dropped_alias}' dropped from '{name}' under '{label}' ({outcome})",
        frozenset({dropped_alias, name}),
        f"alias '{dropped_alias}' of '{name}' is dropped: "
        f"{_describe_file(file, scope)} defines the entry again under '{label}', "
        "and the first definition is kept",
        (holder,),
    )


def _merge_files(
    files: Sequence[pathlib.Path],
    cwd: pathlib.Path | Callable[[], pathlib.Path],
    *,
    merge_duplicates: bool,
    warn_legacy_options: bool,
    gate: ConfigGate | None,
    scope_labels: Mapping[pathlib.Path, str] | None,
    report: bool = True,
    texts: Mapping[pathlib.Path, str] | None = None,
    expanded: dict[str, list[ConfigDict]] | None = None,
    check_conditions: bool = False,
    machine: Machine | None = None,
    narrow: Callable[[list[ConfigDict]], list[ConfigDict]] | None = None,
) -> _Merged:
    """Read *files* weakest first and merge them nearest-wins by destination.

    With *check_conditions*, an entry whose ``if:`` does not match *machine* is
    marked with a ``skip_reason`` and never replaces one that applies. Writers
    leave it off: which entries a file defines does not depend on the machine.
    *narrow* is described in :func:`load_configs`.
    """
    warn = log.warning if report else _no_log
    info = log.info if report else _no_log
    merged: dict[pathlib.Path, ConfigDict] = {}
    origins: dict[pathlib.Path, pathlib.Path] = {}
    alias_origins: dict[pathlib.Path, pathlib.Path] = {}
    fallbacks: dict[pathlib.Path, list[_Definition]] = {}
    skipped_worktrees: dict[pathlib.Path, list[pathlib.Path]] = {}
    other_groups: dict[pathlib.Path, dict[str, str]] = {}
    # Held back, because a stronger file can still replace the entry in use.
    not_overriding: dict[pathlib.Path, list[tuple[object, ...]]] = {}
    notices: list[HandleNotice] = []
    # Protect aliases declared in system or user scopes from project redefinition.
    outside: dict[pathlib.Path, tuple[str, pathlib.Path, ConfigDict]] = {}
    grouped: dict[pathlib.Path, list[tuple[pathlib.Path, ConfigDict]]] = {}
    cwd = _resolve_cwd(cwd)
    labels: dict[pathlib.Path, ScopeLabel] = {
        path: t.cast("ScopeLabel", label)
        for path, label in (scope_labels or {}).items()
    }
    texts_by_real = {os.path.realpath(f): text for f, text in (texts or {}).items()}

    def keep_worktrees(repo: ConfigDict) -> None:
        # By checkout, because entries of different names can share one.
        root = _dir_as_written(repo["workspace_root"], cwd)
        kept = _worktree_destinations(repo.get("worktrees"), root)
        # None of them can be here if the root is in an unknown home.
        skipped_worktrees.setdefault(_dir_as_written(repo["path"], cwd), []).extend(
            path for path in kept if path.is_absolute()
        )

    for file in files:
        if isinstance(file, str):
            file = pathlib.Path(file)
        assert isinstance(file, pathlib.Path)

        file_notices: list[HandleNotice] = []
        pending_logs: list[
            tuple[Callable[..., None], tuple[object, ...], dict[str, object]]
        ] = []
        real = os.path.realpath(file)
        text = texts_by_real.get(real)
        if text is None and expanded is not None and real in expanded:
            repos = expanded[real]
        else:
            repos = _load_file_repos(
                file,
                cwd,
                merge_duplicates=merge_duplicates,
                warn_legacy_options=warn_legacy_options,
                warn=lambda *a, _buf=pending_logs, **kw: _buf.append((warn, a, kw)),
                info=lambda *a, _buf=pending_logs, **kw: _buf.append((info, a, kw)),
                text=text,
                notices=file_notices,
                scope=labels.get(file),
            )
            if text is None and expanded is not None:
                expanded[real] = repos

        # Gated on the expanded entries, not the raw keys: an entry may
        # override its destination with ``path:`` and never touch the
        # workspace root the key declares.
        if gate is not None and not gate(file, repos):
            if any("env" in each for repo in repos for each in conditions_of(repo)):
                for repo in repos:
                    keep_worktrees(repo)
            continue
        for emit_fn, emit_args, emit_kwargs in pending_logs:
            emit_fn(*emit_args, **emit_kwargs)
        notices.extend(file_notices)

        if check_conditions:
            repos, machine = mark_skipped_repos(repos, machine, file=file)

        is_project = labels.get(file) == "project"

        for repo in repos:
            if "groups" in repo and not conditions_of(repo) and not is_project:
                # On every machine, these replace the groups of weaker files.
                other_groups.pop(_identity(repo), None)
        for repo in repos:
            named = other_groups.setdefault(_identity(repo), {})
            why = ""
            if "skip_reason" in repo:
                why = f"{PrivatePath(file)} is skipped: {repo['skip_reason']}"
            named.update(dict.fromkeys(repo.get("groups", []), why))

        for repo in _add_up_groups(repos):
            key = _identity(repo)
            displaced = merged.get(key)
            if "skip_reason" in repo:
                keep_worktrees(repo)
            elif displaced is not None and "skip_reason" in displaced:
                grouped.pop(key, None)
            if displaced is not None and "skip_reason" not in displaced:
                if "skip_reason" in repo:
                    if any(
                        displaced.get(field) != repo.get(field)
                        for field in ("url", "vcs", "working_copy", "alias")
                    ):
                        not_overriding.setdefault(key, []).append(
                            (
                                PrivatePath(file),
                                PrivatePath(origins[key]),
                                PrivatePath(key),
                                repo["skip_reason"],
                            )
                        )
                    continue
                not_overriding.pop(key, None)
                if _entries_diverge(displaced, repo):
                    warn(
                        "%s overrides %s for '%s' (url or vcs differs)",
                        PrivatePath(file),
                        PrivatePath(origins[key]),
                        PrivatePath(key),
                    )
            if "groups" in repo and not is_project:
                grouped.setdefault(key, []).append((file, repo))
            protected = outside.get(key) if is_project else None
            if not conditions_of(repo):
                fallbacks.pop(key, None)
            elif displaced is not None:
                fallbacks.setdefault(key, []).append(
                    _Definition(displaced, origins[key], alias_origins.get(key))
                )
            if displaced is not None:
                repo = _settle_alias(
                    repo,
                    displaced,
                    file=file,
                    old_file=origins[key],
                    protected=protected,
                    scope_labels=labels,
                    notices=notices,
                    cwd=cwd,
                )
                if ("skip_reason" in repo) == ("skip_reason" in displaced):
                    repo = _settle_groups(repo, displaced, adds=is_project)
            if not is_project:
                if repo.get("alias"):
                    outside[key] = (repo["alias"], file, repo)
                    alias_origins[key] = file
                else:
                    outside.pop(key, None)
                    alias_origins.pop(key, None)
            elif protected is not None:
                alias_origins[key] = protected[1]
            elif repo.get("alias"):
                alias_origins[key] = file
            else:
                alias_origins.pop(key, None)
            merged[key] = repo
            origins[key] = file

    for skipped in not_overriding.values():
        for details in skipped:
            warn(
                "%s does not override %s for '%s' here: %s "
                "(url, vcs, target, or alias differs)",
                *details,
            )
    if any(skipped_worktrees.values()):
        for key, repo in merged.items():
            if paths := skipped_worktrees.get(_dir_as_written(repo["path"], cwd)):
                merged[key] = copy.copy(repo)
                merged[key]["skipped_worktrees"] = paths
    for key, named in other_groups.items():
        emptied = ""
        if key in grouped and not grouped[key][-1][1]["groups"]:
            emptied = f"{PrivatePath(grouped[key][-1][0])} has 'groups: []'"
        kept = merged[key].get("groups", [])
        if elsewhere := {
            name: why or emptied for name, why in named.items() if name not in kept
        }:
            merged[key] = copy.copy(merged[key])
            merged[key]["other_groups"] = elsewhere
    kept = list(merged.values()) if narrow is None else narrow(list(merged.values()))
    ids = {id(repo) for repo in kept if "skip_reason" not in repo}
    here = {key: repo for key, repo in merged.items() if id(repo) in ids}
    notices.extend(_shared_handle_notices(here, origins, alias_origins, labels, cwd))
    for key, definitions in grouped.items():
        notices.extend(_lost_group_notices(merged[key], definitions, labels, cwd))
    return _Merged(merged, origins, alias_origins, notices, fallbacks)


_Name = t.TypeVar("_Name")


def _add_up(*stated: Iterable[_Name]) -> list[_Name]:
    """Return every name in the *stated* lists once, in the order they come.

    Two sections for one workspace root have no stronger side, so the groups that
    a file gives an entry are the sum of its sections, in the order of the file.

    Examples
    --------
    >>> _add_up(["web", "web"], ["docs", "web"])
    ['web', 'docs']
    """
    names: list[_Name] = []
    for name in itertools.chain(*stated):
        # Not a set: writers pass values they have not checked, such as a list.
        if name not in names:
            names.append(name)
    return names


def _add_up_groups(repos: Sequence[ConfigDict]) -> list[ConfigDict]:
    """Return the *repos* of one file, each with every group the file gives it.

    A definition that is skipped here adds nothing to one that applies.

    Examples
    --------
    >>> flask = {"name": "flask", "path": pathlib.Path("flask")}
    >>> repos = [{**flask, "groups": ["web"]}, flask, {**flask, "groups": ["docs"]}]
    >>> [repo["groups"] for repo in _add_up_groups(repos)]
    [['web', 'docs'], ['web', 'docs'], ['web', 'docs']]
    """
    stated: dict[tuple[pathlib.Path, bool], list[list[str]]] = {}
    keys = [(_identity(repo), "skip_reason" in repo) for repo in repos]
    for key, repo in zip(keys, repos, strict=True):
        if "groups" in repo:
            stated.setdefault(key, []).append(repo["groups"])
    summed: list[ConfigDict] = []
    for key, repo in zip(keys, repos, strict=True):
        if (sections := stated.get(key)) is not None:
            repo = copy.copy(repo)
            repo["groups"] = _add_up(*sections)
        summed.append(repo)
    return summed


def _settle_groups(
    repo: ConfigDict,
    displaced: ConfigDict,
    *,
    adds: bool,
) -> ConfigDict:
    """Return *repo* with the groups it has once it replaces *displaced*.

    An entry that states no groups inherits them. One that does replaces them,
    unless it only *adds*, as an entry in a project file does.

    Examples
    --------
    >>> weaker = {"name": "flask", "groups": ["web"]}
    >>> _settle_groups({"name": "flask"}, weaker, adds=False)["groups"]
    ['web']
    >>> stated = {"name": "flask", "groups": ["docs"]}
    >>> _settle_groups(stated, weaker, adds=False)["groups"]
    ['docs']
    >>> _settle_groups(stated, weaker, adds=True)["groups"]
    ['web', 'docs']
    """
    if "groups" not in displaced or ("groups" in repo and not adds):
        return repo
    settled = copy.copy(repo)
    settled["groups"] = _add_up(displaced["groups"], repo.get("groups", []))
    return settled


def _lost_group_notices(
    repo: ConfigDict,
    definitions: Sequence[tuple[pathlib.Path, ConfigDict]],
    scope_labels: Mapping[pathlib.Path, ScopeLabel],
    cwd: pathlib.Path,
) -> list[HandleNotice]:
    """Return a notice when *repo* is not in every group its *definitions* state.

    The definitions are the ones that state groups, weakest first. ``groups: []``
    in the last one can only mean to take the entry out, so it is not reported.

    Examples
    --------
    >>> flask = {"name": "flask", "path": pathlib.Path("/code/flask")}
    >>> web = pathlib.Path("/web.yaml"), {**flask, "groups": ["web", "docs"]}
    >>> work = pathlib.Path("/work.yaml"), {**flask, "groups": ["docs"]}
    >>> [n.summary for n in _lost_group_notices(work[1], [web, work], {}, tmp_path)]
    ["'flask' is not in web"]
    """
    *weaker, (file, stated) = definitions
    if not stated["groups"]:
        return []
    kept = repo.get("groups", [])
    lost = {
        group
        for _, definition in weaker
        for group in definition["groups"]
        if group not in kept
    }
    if not lost:
        return []
    holders = []
    for origin, definition in definitions:
        if origin != file and lost.isdisjoint(definition["groups"]):
            continue
        checkout = _dir_as_written(definition["path"], cwd)
        scope = scope_labels.get(origin)
        holders.append(
            _holder_of(definition, "name", origin, scope, cwd, checkout=checkout)
        )
    summary = f"'{repo['name']}' is not in {', '.join(sorted(lost))}"
    return [
        HandleNotice("ungrouped", summary, frozenset(lost), summary, tuple(holders)),
    ]


def _warn_lost_groups(
    notices: Sequence[HandleNotice],
    groups: GroupNames,
) -> None:
    """Warn once per group in *groups* that a stronger file took entries out of.

    Examples
    --------
    >>> caplog = getfixture("caplog")
    >>> flask = Holder(pathlib.Path("/code/flask"), "name", tmp_path, None)
    >>> notice = HandleNotice("ungrouped", "", frozenset({"docs"}), "", (flask,))
    >>> _warn_lost_groups([notice], ["web"])
    >>> _warn_lost_groups([notice], ["docs", "docs"])
    >>> [record.getMessage().partition(",")[0] for record in caplog.records]
    ["/code/flask: left out of the group 'docs'"]
    """
    for group in dict.fromkeys(groups):
        lost = [
            str(PrivatePath(notice.holders[-1].checkout))
            for notice in notices
            if notice.kind == "ungrouped" and group in notice.handles
        ]
        if lost:
            log.warning(
                "%s: left out of the group '%s', because another file states other "
                "groups for it (%s)",
                ", ".join(lost),
                group,
                _HANDLE_POINTER,
            )


def _warn_skipped_groups(repos: Iterable[ConfigDict], groups: GroupNames) -> None:
    """Warn about each entry that is in one of *groups* only on another machine.

    Examples
    --------
    >>> caplog = getfixture("caplog")
    >>> flask = {"name": "flask", "path": pathlib.Path("/code/flask")}
    >>> flask["other_groups"] = {"web": "~/.vcspull.yaml has 'groups: []'"}
    >>> django = {**flask, "path": pathlib.Path("/code/django")}
    >>> _warn_skipped_groups([flask, django], ["docs"])
    >>> _warn_skipped_groups([flask, django], ["web", "web"])
    >>> [record.getMessage().partition(":")[0] for record in caplog.records]
    ['/code/flask', '/code/django']
    """
    for group in dict.fromkeys(groups):
        for repo in repos:
            reason = repo.get("other_groups", {}).get(group)
            if reason:
                log.warning(
                    "%s: not in the group '%s' here, because the definition in %s",
                    PrivatePath(repo["path"]),
                    group,
                    reason,
                )


def _settle_alias(
    repo: ConfigDict,
    displaced: ConfigDict,
    *,
    file: pathlib.Path,
    old_file: pathlib.Path,
    protected: tuple[str, pathlib.Path, ConfigDict] | None,
    scope_labels: Mapping[pathlib.Path, ScopeLabel],
    notices: list[HandleNotice],
    cwd: pathlib.Path,
) -> ConfigDict:
    """Settle the effective alias when *repo* replaces *displaced*."""
    new_alias = repo.get("alias")
    scope = scope_labels.get(file)
    name = repo["name"]
    if protected is not None:
        kept, kept_file, kept_repo = protected
        if new_alias == kept:
            return repo
        kept_holder = _holder_of(
            kept_repo, "alias", kept_file, scope_labels.get(kept_file), cwd
        )
        project_holder = _holder_of(
            repo, "alias" if new_alias else "name", file, scope, cwd
        )
        repo = copy.copy(repo)
        repo["alias"] = kept
        if new_alias:
            first = (
                f"alias '{new_alias}' of the entry '{name}' in "
                f"{_describe_file(file, scope)} is ignored: the entry keeps its "
                f"alias '{kept}', and a project file cannot replace it:"
            )
            last = (
                f"to select the entry as '{new_alias}', put that alias in "
                f"{PrivatePath(kept_file)} in place of '{kept}'; otherwise nothing "
                f"needs doing ({_HANDLE_POINTER})"
            )
            notices.append(
                HandleNotice(
                    "ignored",
                    f"alias '{new_alias}' ignored, alias '{kept}' kept",
                    frozenset({kept, new_alias}),
                    _warning_layout(first, (project_holder, kept_holder), last),
                    (project_holder, kept_holder),
                    aliases=((new_alias, name),),
                )
            )
        else:
            first = (
                f"alias '{kept}' of the entry '{name}' is kept: "
                f"{_describe_file(file, scope)} redefines the entry without it, and "
                "a project file cannot remove it:"
            )
            last = (
                "the alias still selects the entry, so nothing needs doing; pass "
                "--no-project to use your own definition of the entry instead "
                f"({_HANDLE_POINTER})"
            )
            notices.append(
                HandleNotice(
                    "kept",
                    f"alias '{kept}' kept",
                    frozenset({kept}),
                    _warning_layout(first, (kept_holder, project_holder), last),
                    (kept_holder, project_holder),
                )
            )
        return repo
    old_alias = displaced.get("alias")
    if old_alias and new_alias != old_alias:
        old_holder = _holder_of(
            displaced, "alias", old_file, scope_labels.get(old_file), cwd
        )
        new_holder = _holder_of(
            repo, "alias" if new_alias else "name", file, scope, cwd
        )
        outcome = f"with the alias '{new_alias}'" if new_alias else "without an alias"
        if old_holder.scope == "project" or new_holder.scope == "project":
            last = (
                "the project file decides here; pass --no-project to use your "
                f"own definition of the entry ({_HANDLE_POINTER})"
            )
        elif new_alias:
            last = (
                f"an entry holds one alias, so '{old_alias}' stays lost; to use it "
                f"instead of '{new_alias}', change the alias in {PrivatePath(file)} "
                f"({_HANDLE_POINTER})"
            )
        else:
            last = (
                f"to keep it, add 'alias: {old_alias}' to the entry in "
                f"{PrivatePath(file)} ({_HANDLE_POINTER})"
            )
        first = (
            f"alias '{old_alias}' of the entry '{name}' is lost: "
            f"{_describe_file(file, scope)} replaces the entry {outcome}:"
        )
        notices.append(
            HandleNotice(
                "lost",
                f"alias '{old_alias}' lost",
                frozenset({old_alias}),
                _warning_layout(first, (old_holder, new_holder), last),
                (old_holder, new_holder),
                aliases=((old_alias, name),),
            )
        )
    return repo


def _holder_of(
    repo: ConfigDict,
    kind: HandleKind,
    file: pathlib.Path,
    scope: ScopeLabel | None,
    cwd: pathlib.Path,
    *,
    checkout: pathlib.Path | None = None,
) -> Holder:
    """Return the :class:`Holder` for an expanded entry, by default at its path."""
    return Holder(
        checkout or entry_directory(repo, cwd, file=file),
        kind,
        file,
        scope,
        repo.get("workspace_root"),
        repo["name"],
    )


def effective_entries(
    files: Sequence[pathlib.Path],
    *,
    cwd: pathlib.Path,
    scope_labels: Mapping[pathlib.Path, str] | None = None,
    texts: Mapping[pathlib.Path, str] | None = None,
    expanded: dict[str, list[ConfigDict]] | None = None,
) -> list[ConfigDict]:
    r"""Return merged entries for *files* silently, substituting *texts* in memory.

    Examples
    --------
    >>> cfg = tmp_path / "repos.yaml"
    >>> _ = cfg.write_text(
    ...     "~/w/:\n  docs: git+https://example.com/d.git\n",
    ...     encoding="utf-8",
    ... )
    >>> [r["name"] for r in effective_entries([cfg], cwd=tmp_path)]
    ['docs']
    """
    return list(
        _merge_files(
            files,
            cwd,
            merge_duplicates=True,
            warn_legacy_options=False,
            gate=None,
            scope_labels=scope_labels,
            report=False,
            texts=texts,
            expanded=expanded,
        ).entries.values()
    )


def handle_notices(
    files: Sequence[pathlib.Path],
    *,
    cwd: pathlib.Path,
    gate: ConfigGate | None = None,
    scope_labels: Mapping[pathlib.Path, str] | None = None,
    machine: Machine | None = None,
) -> list[HandleNotice]:
    r"""Return every handle notice of the merge without logging.

    Examples
    --------
    >>> cfg = tmp_path / "repos.yaml"
    >>> _ = cfg.write_text(
    ...     "~/w/:\n  a: {repo: git+https://e.com/a.git, alias: x}\n"
    ...     "  x: git+https://e.com/x.git\n",
    ...     encoding="utf-8",
    ... )
    >>> [n.summary for n in handle_notices([cfg], cwd=tmp_path)]
    ["handle 'x'"]
    """
    return _merge_files(
        files,
        cwd,
        merge_duplicates=True,
        warn_legacy_options=False,
        gate=gate,
        scope_labels=scope_labels,
        report=False,
        check_conditions=True,
        machine=machine,
    ).notices


def _shared_handle_notices(
    merged: Mapping[pathlib.Path, ConfigDict],
    origins: Mapping[pathlib.Path, pathlib.Path],
    alias_origins: Mapping[pathlib.Path, pathlib.Path],
    scope_labels: Mapping[pathlib.Path, ScopeLabel],
    cwd: pathlib.Path,
    *,
    in_file: bool = False,
) -> list[HandleNotice]:
    """Return one notice per handle shared across distinct checkouts."""
    notices: list[HandleNotice] = []
    for handle, group in sorted(_shared_handles(merged).items()):
        holders = tuple(
            _holder_of(
                repo,
                kind,
                alias_origins.get(key, origins[key])
                if kind == "alias"
                else origins[key],
                scope_labels.get(
                    alias_origins.get(key, origins[key])
                    if kind == "alias"
                    else origins[key]
                ),
                cwd,
            )
            for key, kind, repo in group
        )
        where = " in this file" if in_file else ""
        first = (
            f"handle '{handle}' is shared by {len(holders)} entries{where}; "
            f"{_SELECTION}:"
        )
        remedy = (
            _handle_remedy(
                holders,
                shared=True,
                pointer=f"other files may hold it too; {_HANDLE_POINTER}",
            )
            if in_file
            else _handle_remedy(holders, shared=True)
        )
        template = _warning_layout(first, holders, remedy)
        notices.append(
            HandleNotice(
                "shared",
                f"handle '{handle}'",
                frozenset({handle}),
                template.replace(_SELECTION, _SELECTION_NO_TERM),
                holders,
                template,
                tuple(
                    (handle, repo["name"])
                    for _key, kind, repo in group
                    if kind == "alias"
                ),
            )
        )
    return notices


_MapKey = t.TypeVar("_MapKey")


def _expand_leniently(
    config_data: Mapping[_MapKey, object],
    *,
    cwd: pathlib.Path,
) -> list[ConfigDict]:
    """Expand valid entries in *config_data*, skipping malformed entries."""
    usable: dict[str, dict[str, str | Mapping[str, object]]] = {
        label: {
            key: value
            for key, value in section.items()
            if isinstance(key, str) and isinstance(value, (str, dict))
        }
        for label, section in config_data.items()
        if isinstance(label, str) and isinstance(section, dict)
    }
    try:
        return extract_repos(usable, cwd=cwd)
    except (exc.VCSPullError, AssertionError, TypeError, ValueError, AttributeError):
        pass
    repos: list[ConfigDict] = []
    for label, section in usable.items():
        for key, value in section.items():
            repo = expand_single_entry(label, key, value, cwd=cwd)
            if repo is not None:
                repos.append(repo)
    return repos


def find_raw_entry_at_checkout(
    raw_config: Mapping[str, object],
    checkout: pathlib.Path,
    *,
    cwd: pathlib.Path,
    file: pathlib.Path | None = None,
) -> tuple[str, str, str | dict[str, t.Any]] | None:
    """Return ``(section_label, entry_key, entry_value)`` reaching *checkout*.

    *file* is where *raw_config* comes from, for error messages.

    Examples
    --------
    >>> raw = {
    ...     "~/work/": {"weird": {"repo": "git+https://e.com/d.git", "path": "/w/docs"}}
    ... }
    >>> find_raw_entry_at_checkout(raw, pathlib.Path("/w/docs"), cwd=pathlib.Path("/"))
    ('~/work/', 'weird', {'repo': 'git+https://e.com/d.git', 'path': '/w/docs'})
    """
    target = pathlib.Path(os.path.normpath(checkout))
    for label, section in raw_config.items():
        if not isinstance(label, str) or not isinstance(section, Mapping):
            continue
        for key, value in section.items():
            if not isinstance(key, str) or not isinstance(value, (str, dict)):
                continue
            repo = expand_single_entry(label, key, value, cwd=cwd)
            if repo is not None and entry_directory(repo, cwd, file=file) == target:
                return label, key, value
    return None


def file_handle_notices(
    config_data: Mapping[str, object],
    file: pathlib.Path,
    *,
    scope: ScopeLabel | None,
    cwd: pathlib.Path,
) -> list[HandleNotice]:
    """Return shared-handle notices inside one configuration file's data.

    Examples
    --------
    >>> data = {
    ...     "/w/": {
    ...         "a": {"repo": "git+https://e.com/a.git", "alias": "x"},
    ...         "x": "git+https://e.com/x.git",
    ...     },
    ... }
    >>> [n.summary for n in file_handle_notices(
    ...     data, pathlib.Path("/c.yaml"), scope="user", cwd=pathlib.Path("/")
    ... )]
    ["handle 'x'"]
    """
    repos = _expand_leniently(config_data, cwd=cwd)
    merged = {_identity(repo): repo for repo in repos}
    by_key = dict.fromkeys(merged, file)
    return _shared_handle_notices(
        merged,
        by_key,
        by_key,
        {file: scope} if scope else {},
        cwd,
        in_file=True,
    )


def _shared_handles(
    merged: Mapping[pathlib.Path, ConfigDict],
) -> dict[str, list[tuple[pathlib.Path, HandleKind, ConfigDict]]]:
    """Return case-sensitive handles claimed by two or more entries, one an alias."""
    claims: dict[str, list[tuple[pathlib.Path, HandleKind, ConfigDict]]] = {}
    for key, repo in merged.items():
        claims.setdefault(repo["name"], []).append((key, "name", repo))
        alias = repo.get("alias")
        if alias:
            claims.setdefault(alias, []).append((key, "alias", repo))
    return {
        handle: sorted(group, key=lambda claim: (str(claim[0]), claim[1]))
        for handle, group in claims.items()
        if len({key for key, _kind, _repo in group}) >= 2
        and any(kind == "alias" for _key, kind, _repo in group)
    }


def _identity(repo: ConfigDict) -> pathlib.Path:
    """Return the merge identity of an entry: its checkout parent and name."""
    return pathlib.Path(repo["path"]).parent / repo["name"]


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


_SkipReason: t.TypeAlias = t.Literal[
    "outside directory", "hg command option", "env condition"
]


class _Skip(t.NamedTuple):
    """Why a project file is skipped, and the entry that causes it.

    Attributes
    ----------
    reason : _SkipReason
        The limit of project files that it breaks.
    entry : str | None
        The place in the file, or ``None`` when the whole file is the cause.
    """

    reason: _SkipReason
    entry: str | None = None


def _project_limit(
    skip: _Skip,
    source: scopes.ConfigSource | None = None,
) -> tuple[str, str]:
    """Return the verb and object for what *source*, or any project, may not do.

    Examples
    --------
    >>> _project_limit(_Skip("outside directory"))
    ('target', 'paths outside their directory')
    >>> _project_limit(_Skip("env condition", "flask"))
    ('use', "if.env, as 'flask' does")
    """
    root = PrivatePath(os.path.realpath(source.root)) if source else "their directory"
    limits: dict[_SkipReason, tuple[str, str]] = {
        "outside directory": ("target", f"paths outside {root}"),
        "hg command option": ("set", "hg.ssh or hg.remote_cmd"),
        "env condition": ("use", "if.env"),
    }
    verb, what = limits[skip.reason]
    return verb, f"{what}, as {skip.entry!r} does" if skip.entry else what


def _project_symlink_escapes(source: scopes.ConfigSource) -> bool:
    """Return whether a project config file is a symlink outside *source.root*."""
    return (
        source.scope == "project"
        and source.path.is_symlink()
        and not scopes._is_within(scopes._real(source.path), scopes._real(source.root))
    )


def _has_command_options(value: object) -> bool:
    """Return whether an entry mapping sets Mercurial command options."""
    if not isinstance(value, Mapping):
        return False
    return any(
        isinstance(block := value.get(key), Mapping)
        and bool(block.get("ssh") or block.get("remote_cmd"))
        for key in ("hg", "hg_options", "options")
    )


def _entry_limit(value: object) -> _SkipReason | None:
    """Return what an entry does that a project file may not, or ``None``.

    Examples
    --------
    >>> _entry_limit({"repo": "hg+https://hg.nginx.org/nginx", "hg": {"ssh": "ssh"}})
    'hg command option'
    >>> flask = "git+https://github.com/pallets/flask.git"
    >>> _entry_limit({"repo": flask, "if": {"env": {"CI": "*"}}})
    'env condition'
    """
    if _has_command_options(value):
        return "hg command option"
    # What a clone syncs is visible to the hosts it names, so a condition on a
    # variable would tell them its value.
    if isinstance(value, Mapping) and isinstance(value.get("if"), Mapping):
        return "env condition" if "env" in value["if"] else None
    return None


def _repos_skip_reason(
    source: scopes.ConfigSource,
    repos: Iterable[ConfigDict],
    *,
    cwd: pathlib.Path,
) -> _Skip | None:
    """Return why expanded *repos* from *source* must be skipped, or ``None``."""
    if source.scope != "project":
        return None
    repo_list = list(repos)
    if any("env" in repo.get("file_if", {}) for repo in repo_list):
        return _Skip("env condition")
    if scopes.escaping_destinations(
        repo_destinations(repo_list, cwd=cwd),
        config_dir=source.root,
        cwd=cwd,
    ):
        return _Skip("outside directory")
    for repo in repo_list:
        if limit := _entry_limit(repo):
            return _Skip(limit, repo["name"])
    return None


def _warn_escaping_project_source(
    source: scopes.ConfigSource,
    skip: _Skip,
) -> None:
    """Emit a one-line warning when a discovered project config is skipped.

    Examples
    --------
    >>> src = scopes.ConfigSource("project", tmp_path / ".vcspull.yaml", tmp_path)
    >>> _warn_escaping_project_source(src, _Skip("outside directory"))
    """
    cfg = PrivatePath(source.path)
    verb, what = _project_limit(skip, source)
    log.warning(
        "skipping %s: project configs cannot %s %s "
        "(pass -f %s or link it in user config)",
        cfg,
        verb,
        what,
        cfg,
    )


def _warn_moving_roots(
    file: pathlib.Path, repos: Sequence[ConfigDict], *, cwd: pathlib.Path
) -> None:
    """Warn if a relative root of *file* is not where the file is.

    Relative roots start from *cwd*, so a run in a subfolder finds other checkouts.
    """
    for root in dict.fromkeys(repo["workspace_root"] for repo in repos):
        here = canonicalize_workspace_path(root, cwd=cwd)
        if here != canonicalize_workspace_path(root, cwd=file.parent):
            log.warning(
                "%s: '%s' is %s when you run vcspull here. Run it in %s, or write the "
                "root in full.",
                PrivatePath(file),
                root,
                PrivatePath(here),
                PrivatePath(file.parent),
            )


def load_scoped_configs(
    config_path: pathlib.Path | None = None,
    *,
    cwd: pathlib.Path | None = None,
    include_project: bool = True,
    warn_legacy_options: bool = True,
    report: bool = True,
    terms: Sequence[str] = (),
    groups: GroupNames = (),
    narrow: Callable[[list[ConfigDict]], list[ConfigDict]] | None = None,
    notices_out: list[HandleNotice] | None = None,
    machine: Machine | None = None,
) -> list[ConfigDict]:
    """Return every repository the configuration scopes in effect define.

    An explicit *config_path* replaces the whole stack. Otherwise the system,
    user, and project scopes are unioned nearest-wins, and any project config
    whose destinations resolve outside its own directory is skipped with a
    warning. An entry with a ``skip_reason`` does not apply on this machine, and
    the CLI does not sync it.

    Parameters
    ----------
    config_path : pathlib.Path, optional
        Explicit configuration file from ``-f``/``--file``. ``$VAR`` and a leading
        ``~`` are expanded.
    cwd : pathlib.Path, optional
        Working directory the project walk starts from.
    include_project : bool
        Set ``False`` to skip the project scope entirely (``--no-project``).
    warn_legacy_options : bool
        Warn about entries still using top-level ``rev``/``shallow``/``depth``.
    report : bool
        Log warnings when skipping out-of-directory project configs. Set
        ``False`` when emitting machine-readable ``--json`` / ``--ndjson``
        streams on ``stdout``.
    terms : Sequence[str]
        Terms of the command; see :func:`load_configs`.
    groups : GroupNames
        Groups the command selects; see :func:`load_configs`.
    narrow : Callable, optional
        Applies the other options of the command; see :func:`load_configs`.
    notices_out : list of HandleNotice, optional
        Receives every handle notice; see :func:`load_configs`.
    machine : Machine, optional
        Facts to check ``if:`` against; see :func:`load_configs`.
    """
    cwd = cwd or pathlib.Path.cwd()

    if config_path is not None:
        config_path = expand_config_path(config_path)
        return load_configs(
            [config_path],
            cwd=cwd,
            warn_legacy_options=warn_legacy_options,
            scope_labels={config_path: "explicit"},
            report=report,
            terms=terms,
            groups=groups,
            narrow=narrow,
            notices_out=notices_out,
            machine=machine,
        )

    sources: list[scopes.ConfigSource] = []
    for source in scopes.resolve_sources(cwd=cwd, include_project=include_project):
        if _project_symlink_escapes(source):
            if report:
                _warn_escaping_project_source(source, _Skip("outside directory"))
            continue
        sources.append(source)
    by_path = {source.path: source for source in sources}

    def gate(path: pathlib.Path, repos: Sequence[ConfigDict]) -> bool:
        source = by_path[path]
        skip = _repos_skip_reason(source, repos, cwd=cwd)
        if skip is None:
            if report and source.scope == "project":
                _warn_moving_roots(path, repos, cwd=cwd)
            return True
        if report:
            _warn_escaping_project_source(source, skip)
        return False

    return load_configs(
        [source.path for source in sources],
        cwd=cwd,
        warn_legacy_options=warn_legacy_options,
        gate=gate,
        scope_labels={source.path: source.scope for source in sources},
        report=report,
        terms=terms,
        groups=groups,
        narrow=narrow,
        notices_out=notices_out,
        machine=machine,
    )


@dataclasses.dataclass(frozen=True)
class KnownEntry:
    """Effective repository entry seen across active scopes by configuration writers.

    Attributes
    ----------
    identity : pathlib.Path
        Merge identity, ``path.parent / name``.
    name : str
        Resolved repository name (``name:`` override, else workspace entry key).
    alias : str | None
        Effective non-redundant ``alias`` after scope merging, or ``None``.
    file : pathlib.Path
        Winning configuration file defining the entry.
    scope : ScopeLabel
        Configuration scope tier of ``file``.
    checkout : pathlib.Path | None
        Normalized checkout directory, or ``None`` to fall back to ``identity``.
    alias_file : pathlib.Path | None
        Configuration file declaring ``alias`` when preserved across a project
        override, or ``None`` when ``file`` itself declares ``alias``.
    alias_scope : ScopeLabel | None
        Configuration scope tier of ``alias_file``, or ``None`` when matching
        ``scope``.
    fallbacks : tuple[KnownEntry, ...]
        Weaker definitions of the entry, in effect where the ``if:`` of this one
        is not met.
    url : str
        Repository URL, as the loader returns it.

    Examples
    --------
    >>> entry = KnownEntry(
    ...     pathlib.Path("/w/docs"), "docs", "lt-docs", pathlib.Path("/c.yaml"), "user"
    ... )
    >>> entry.where
    PosixPath('/w/docs')
    """

    identity: pathlib.Path
    name: str
    alias: str | None
    file: pathlib.Path
    scope: ScopeLabel
    checkout: pathlib.Path | None = None
    alias_file: pathlib.Path | None = None
    alias_scope: ScopeLabel | None = None
    fallbacks: tuple[KnownEntry, ...] = ()
    url: str = ""

    @property
    def where(self) -> pathlib.Path:
        """Checkout directory (falls back to ``identity``)."""
        return self.checkout or self.identity

    @property
    def effective_alias_scope(self) -> ScopeLabel:
        """Scope tier that owns ``alias``."""
        return self.alias_scope or self.scope

    def holder(self, kind: HandleKind) -> Holder:
        """Return this definition formatted as a :class:`Holder`.

        Examples
        --------
        >>> entry = KnownEntry(
        ...     pathlib.Path("/w/docs"), "docs", "lt-docs",
        ...     pathlib.Path("/c.yaml"), "user",
        ... )
        >>> print(entry.holder("alias"))
        '/w/docs' (alias, /c.yaml (user scope))
        """
        if kind == "alias":
            return Holder(
                self.where,
                kind,
                self.alias_file or self.file,
                self.alias_scope or self.scope,
            )
        return Holder(self.where, kind, self.file, self.scope)


def active_scope_files(
    *,
    cwd: pathlib.Path | None = None,
    include_project: bool = True,
) -> list[tuple[pathlib.Path, ScopeLabel]]:
    r"""Return ``(path, scope)`` pairs for all existing files in the active stack.

    Examples
    --------
    >>> with getfixture("monkeypatch").context() as patch:
    ...     patch.setenv("HOME", str(tmp_path))
    ...     patch.delenv("XDG_CONFIG_HOME", raising=False)
    ...     _ = (tmp_path / ".vcspull.yaml").write_text("{}\n", encoding="utf-8")
    ...     [
    ...         (p.name, s)
    ...         for p, s in active_scope_files(cwd=tmp_path)
    ...         if p.parent == tmp_path
    ...     ]
    [('.vcspull.yaml', 'user')]
    """
    cwd = cwd or pathlib.Path.cwd()
    return [
        (source.path, t.cast("ScopeLabel", source.scope))
        for source in scopes.resolve_sources(cwd=cwd, include_project=include_project)
        if _project_skip_reason(source, cwd=cwd) is None
    ]


def in_active_stack(
    file: pathlib.Path,
    *,
    cwd: pathlib.Path | None = None,
    include_project: bool = True,
) -> bool:
    r"""Return whether a command without ``--file`` reads *file*.

    A file that is not there yet counts if it will be read once it is written.

    Examples
    --------
    >>> with getfixture("monkeypatch").context() as patch:
    ...     patch.setenv("HOME", str(tmp_path))
    ...     patch.delenv("XDG_CONFIG_HOME", raising=False)
    ...     file = tmp_path / ".vcspull.yaml"
    ...     _ = file.write_text("{}\n", encoding="utf-8")
    ...     in_active_stack(file, cwd=tmp_path)
    ...     in_active_stack(tmp_path / "server.yaml", cwd=tmp_path)
    True
    False
    """
    if not file.exists():
        return scopes.reads_new_file(
            file,
            cwd=cwd or pathlib.Path.cwd(),
            include_project=include_project,
        )
    return os.path.realpath(file) in {
        os.path.realpath(active)
        for active, _ in active_scope_files(cwd=cwd, include_project=include_project)
    }


# What stops one file from loading, where the caller goes on without it.
_LOAD_ERRORS = (exc.VCSPullError, RecursionError, TypeError, ValueError, OSError)


def _load_silently(file: pathlib.Path, cwd: pathlib.Path) -> list[ConfigDict]:
    r"""Return the entries of *file* without printing a warning about it.

    Examples
    --------
    >>> file = tmp_path / "silent.yaml"
    >>> _ = file.write_text("/c/: {jq: git+https://example.com/jq.git}", "utf-8")
    >>> [repo["name"] for repo in _load_silently(file, tmp_path)]
    ['jq']
    """
    return _load_file_repos(
        file,
        cwd,
        merge_duplicates=True,
        warn_legacy_options=False,
        warn=_no_log,
        info=_no_log,
    )


def _load_known_entries(
    *,
    cwd: pathlib.Path | None = None,
    include_project: bool = True,
    report: bool = True,
    expanded: dict[str, list[ConfigDict]] | None = None,
    problems: list[str] | None = None,
) -> list[KnownEntry]:
    """Return effective post-merge entries across the configuration scopes in effect."""
    cwd = cwd or pathlib.Path.cwd()
    sources = scopes.resolve_sources(cwd=cwd, include_project=include_project)
    valid_sources: list[scopes.ConfigSource] = []
    cached = expanded if expanded is not None else {}

    def record_problem(line: str) -> None:
        if problems is not None:
            problems.append(line)
        if report:
            log.warning("%s", line)

    for source in sources:
        if _project_symlink_escapes(source):
            record_problem(
                f"{PrivatePath(source.path)} targets paths outside "
                f"{PrivatePath(os.path.realpath(source.root))} and was skipped; "
                "handles in it were not checked"
            )
            continue
        try:
            repos = _load_silently(source.path, cwd)
        except _LOAD_ERRORS as e:
            reason = shorten_reason(
                " ".join(str(e).split()).removeprefix(f"{PrivatePath(source.path)}: ")
            )
            record_problem(
                f"{PrivatePath(source.path)} could not be read ({reason}); "
                "handles in it were not checked"
            )
            continue
        cached[os.path.realpath(source.path)] = repos
        if skip := _repos_skip_reason(source, repos, cwd=cwd):
            verb, what = _project_limit(skip, source)
            record_problem(
                f"{PrivatePath(source.path)} {verb}s {what} and was skipped; "
                "handles in it were not checked"
            )
            continue
        valid_sources.append(source)

    scope_by_path: dict[pathlib.Path, ScopeLabel] = {
        source.path: t.cast("ScopeLabel", source.scope) for source in valid_sources
    }
    merged = _merge_files(
        [source.path for source in valid_sources],
        cwd,
        merge_duplicates=True,
        warn_legacy_options=False,
        gate=None,
        scope_labels=scope_by_path,
        report=False,
        expanded=cached,
    )

    def known(
        key: pathlib.Path,
        definition: _Definition,
        fallbacks: tuple[KnownEntry, ...] = (),
    ) -> KnownEntry:
        repo, file, alias_file = definition
        try:
            checkout = entry_directory(repo, cwd, file=file)
        except exc.VCSPullError:
            # In the home of a user that this machine does not have.
            checkout = None
        return KnownEntry(
            identity=key,
            name=repo["name"],
            alias=repo.get("alias"),
            file=file,
            scope=scope_by_path[file],
            checkout=checkout,
            alias_file=alias_file,
            alias_scope=scope_by_path[alias_file] if alias_file else None,
            fallbacks=fallbacks,
            url=repo["url"],
        )

    return [
        known(
            key,
            _Definition(repo, merged.origins[key], merged.alias_origins.get(key)),
            tuple(known(key, weaker) for weaker in merged.fallbacks.get(key, ())),
        )
        for key, repo in merged.entries.items()
    ]


def _every_definition(known: Iterable[KnownEntry]) -> list[KnownEntry]:
    """Return *known* with the definitions that apply on other machines.

    Examples
    --------
    >>> weaker = KnownEntry(
    ...     pathlib.Path("/w/docs"), "docs", "d", pathlib.Path("/a.yaml"), "user"
    ... )
    >>> stronger = dataclasses.replace(weaker, alias=None, fallbacks=(weaker,))
    >>> [entry.alias for entry in _every_definition([stronger])]
    [None, 'd']
    """
    return [each for entry in known for each in (entry, *entry.fallbacks)]


def shorten_reason(text: str, *, limit: int = 300) -> str:
    r"""Collapse *text* onto one line, truncating on a word boundary.

    Examples
    --------
    >>> shorten_reason("one\n  two  three")
    'one two three'
    >>> shorten_reason("alpha beta gamma", limit=12)
    'alpha beta...'
    """
    one = " ".join(str(text).split())
    if len(one) <= limit:
        return one
    return one[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "..."


def _no_log(*args: object, **kwargs: object) -> None:
    """No-op logger callback for silent merges."""


def _known_from_raw(
    raw_config: Mapping[str, object],
    file: pathlib.Path,
    scope: ScopeLabel,
    *,
    cwd: pathlib.Path,
) -> list[KnownEntry]:
    """Return :class:`KnownEntry` items from a raw configuration mapping."""
    repos = _expand_leniently(raw_config, cwd=cwd)
    return [
        KnownEntry(
            identity=_identity(repo),
            name=repo["name"],
            alias=repo.get("alias"),
            file=file,
            scope=scope,
            checkout=entry_directory(repo, cwd, file=file),
        )
        for repo in repos
    ]


def _known_conflict(
    known: Sequence[KnownEntry],
    name: str,
    alias: str | None,
    *,
    identity: pathlib.Path | None,
    project: bool | None,
) -> tuple[str, Holder] | None:
    """Return the first handle collision as ``(reason, holder)``."""
    for entry in known:
        if entry.identity == identity:
            continue
        if (
            entry.alias
            and entry.alias == name
            and (
                project is None or (entry.effective_alias_scope == "project") == project
            )
        ):
            held = entry.holder("alias")
            return f"name {name!r} equals the alias of {held}", held
        if (
            alias is not None
            and entry.name == alias
            and (project is None or (entry.scope == "project") == project)
        ):
            held = entry.holder("name")
            return f"alias {alias!r} equals the name of {held}", held
        if (
            alias is not None
            and entry.alias
            and entry.alias == alias
            and (
                project is None or (entry.effective_alias_scope == "project") == project
            )
        ):
            held = entry.holder("alias")
            return f"alias {alias!r} equals the alias of {held}", held
    return None


def file_scope(
    file: pathlib.Path,
    *,
    explicit: bool = False,
    cwd: pathlib.Path | None = None,
) -> ScopeLabel:
    """Return the scope label printed in handle diagnostics for *file*.

    Examples
    --------
    >>> file_scope(pathlib.Path("/c/a.yaml"), explicit=True)
    'explicit'
    """
    if explicit:
        return "explicit"
    cwd = cwd or pathlib.Path.cwd()
    real = os.path.realpath(file)
    for source in scopes.resolve_sources(cwd=cwd):
        if os.path.realpath(source.path) == real:
            return t.cast("ScopeLabel", source.scope)
    classified = scopes.classify_scope(file, cwd=cwd, home=pathlib.Path.home())
    if classified == "external":
        return "explicit"
    return t.cast("ScopeLabel", classified)


def scope_of_file(
    file: pathlib.Path,
    known: Sequence[KnownEntry],
    *,
    explicit: bool = False,
    cwd: pathlib.Path | None = None,
) -> ScopeLabel:
    """Return the scope of *file* from *known*, falling back to :func:`file_scope`.

    Examples
    --------
    >>> scope_of_file(pathlib.Path("/h/a.yaml"), [], explicit=True)
    'explicit'
    """
    if explicit:
        return "explicit"
    real = os.path.realpath(file)
    for entry in known:
        if os.path.realpath(entry.file) == real:
            return entry.scope
    return file_scope(file, explicit=False, cwd=cwd)


def check_alias_conflict(
    raw_config: Mapping[str, object],
    name: str,
    alias: str | None = None,
    *,
    known: Sequence[KnownEntry] = (),
    identity: pathlib.Path | None = None,
    target: pathlib.Path | None = None,
    cwd: pathlib.Path | None = None,
    as_loaded: bool = False,
    explicit: bool = False,
) -> str | None:
    """Return why a writer must refuse ``name`` or ``alias``, or ``None``.

    Examples
    --------
    >>> other = KnownEntry(
    ...     pathlib.Path("/r/docs"), "docs", "shared",
    ...     pathlib.Path("/h/a.yaml"), "user",
    ... )
    >>> print(check_alias_conflict({}, "new", "shared", known=[other]))
    alias 'shared' equals the alias of '/r/docs' (alias, /h/a.yaml (user scope))
    >>> print(check_alias_conflict({}, "new", "new"))
    alias 'new' equals its own name
    """
    if alias is not None and alias == name:
        return f"alias {alias!r} equals its own name"
    cwd = cwd or pathlib.Path.cwd()
    known = other_known = _every_definition(known)
    if target is not None:
        target_real = os.path.realpath(target)
        target_scope = scope_of_file(target, known, explicit=explicit, cwd=cwd)
        if as_loaded and any(
            os.path.realpath(entry.file) == target_real for entry in known
        ):
            target_entries = [
                dataclasses.replace(
                    entry,
                    scope=target_scope,
                    alias_scope=(
                        target_scope
                        if entry.alias_file is None
                        or os.path.realpath(entry.alias_file) == target_real
                        else entry.alias_scope
                    ),
                )
                for entry in known
                if os.path.realpath(entry.file) == target_real
            ]
        else:
            target_entries = _known_from_raw(raw_config, target, target_scope, cwd=cwd)
        in_target = _known_conflict(
            target_entries, name, alias, identity=identity, project=None
        )
        if in_target is not None:
            return in_target[0]
        other_known = [
            entry for entry in known if os.path.realpath(entry.file) != target_real
        ]
    in_stack = _known_conflict(
        other_known, name, alias, identity=identity, project=False
    )
    return in_stack[0] if in_stack is not None else None


def project_handle_warning(
    known: Sequence[KnownEntry],
    name: str,
    alias: str | None = None,
    *,
    identity: pathlib.Path | None = None,
    target: pathlib.Path | None = None,
) -> str | None:
    """Return a warning when only a project file above ``cwd`` holds the handle.

    Examples
    --------
    >>> held = KnownEntry(
    ...     pathlib.Path("/r/docs"), "docs", "shared",
    ...     pathlib.Path("/p/.vcspull.yaml"), "project",
    ... )
    >>> print(project_handle_warning([held], "new", "shared"))
    alias 'shared' equals the alias of '/r/docs' (alias, /p/.vcspull.yaml (...
    """
    known = _every_definition(known)
    candidates = (
        [
            entry
            for entry in known
            if os.path.realpath(entry.file) != os.path.realpath(target)
        ]
        if target is not None
        else known
    )
    found = _known_conflict(candidates, name, alias, identity=identity, project=True)
    if found is None:
        return None
    conflict, holder = found
    return (
        f"{conflict}; the handle will select both from inside that project; "
        f"{_handle_remedy([holder])}"
    )


def override_warning(
    known: Iterable[KnownEntry],
    identity: pathlib.Path,
    url: str,
    *,
    target: pathlib.Path,
    cwd: pathlib.Path,
    include_project: bool = True,
) -> str | None:
    r"""Return a warning if a stronger file than *target* has another URL there.

    A new entry in *target* is then valid, but no command run from *cwd* uses it.

    Examples
    --------
    >>> with getfixture("monkeypatch").context() as patch:
    ...     patch.setenv("HOME", str(tmp_path / "home"))
    ...     patch.delenv("XDG_CONFIG_HOME", raising=False)
    ...     file = tmp_path / ".vcspull.yaml"
    ...     _ = file.write_text("./: {jq: git+https://e.com/jq.git}", "utf-8")
    ...     known = known_entries_for_writer(cwd=tmp_path)
    ...     home = tmp_path / "home" / ".vcspull.yaml"
    ...     for url in ("git+https://e.com/jq.git", "git+https://e.com/fork.git"):
    ...         warning = override_warning(
    ...             known, tmp_path / "jq", url, target=home, cwd=tmp_path
    ...         )
    ...         print(warning and warning.partition(": ")[0])
    None
    'jq' has no effect here
    """
    strongest = next((entry for entry in known if entry.identity == identity), None)
    added = expand_single_entry(f"{identity.parent}/", identity.name, url, cwd=cwd)
    if strongest is None or added is None or strongest.url == added["url"]:
        return None
    files = [
        os.path.realpath(file)
        for file, _scope in active_scope_files(cwd=cwd, include_project=include_project)
    ]
    place = os.path.realpath(target)
    if place in files:
        overridden = files.index(os.path.realpath(strongest.file)) > files.index(place)
    else:
        # Nothing is known about the order of a file that is yet to be written.
        overridden = strongest.scope == "project"
    if not overridden:
        return None
    return (
        f"'{identity.name}' has no effect here: {PrivatePath(strongest.file)} "
        f"overrides it, with the URL {strongest.url}"
    )


def known_entries_for_writer(
    *,
    cwd: pathlib.Path | None = None,
    include_project: bool = True,
    report: bool = True,
    expanded: dict[str, list[ConfigDict]] | None = None,
    problems: list[str] | None = None,
) -> list[KnownEntry]:
    r"""Return effective post-merge definitions across scopes for writer checks.

    Examples
    --------
    >>> with getfixture("monkeypatch").context() as patch:
    ...     patch.setenv("HOME", str(tmp_path))
    ...     patch.delenv("XDG_CONFIG_HOME", raising=False)
    ...     cfg = tmp_path / ".vcspull.yaml"
    ...     _ = cfg.write_text(
    ...         "~/w/:\n  a: git+https://e.com/a.git\n", encoding="utf-8"
    ...     )
    ...     [e.scope for e in known_entries_for_writer(cwd=tmp_path)]
    ['user']
    """
    return _load_known_entries(
        cwd=cwd,
        include_project=include_project,
        report=report,
        expanded=expanded,
        problems=problems,
    )


def _conditional_entries(
    file: pathlib.Path,
    cwd: pathlib.Path,
    *,
    report: bool = True,
) -> list[ConfigDict]:
    r"""Return the entries with ``if:`` of a *file* that does not load.

    A mistake in one entry must not hide the conditions of the others, so only
    what decides the checkout is read, and any URL stands in for the real one.

    Examples
    --------
    >>> file = tmp_path / "work.yaml"
    >>> _ = file.write_text(
    ...     "/c/: {jq-dev: {url: 5, name: jq, if: {user: a}}}\n7: {flask: {if: }}",
    ...     encoding="utf-8",
    ... )
    >>> [str(entry["path"]) for entry in _conditional_entries(file, tmp_path)]
    ['/c/jq', '...7/flask']
    """
    try:
        items = DuplicateAwareConfigReader.load_items(file)
    except (yaml.YAMLError, *_LOAD_ERRORS) as error:
        if report:
            log.warning(
                "%s could not be read (%s); conditions in it were not checked",
                PrivatePath(file),
                shorten_reason(" ".join(str(error).split())),
            )
        return []
    condition, items = split_condition(items)
    entries: list[ConfigDict] = []
    for label, section in items:
        if not isinstance(section, dict):
            continue
        fields = {
            str(key): value if isinstance(value, dict) else {}
            for key, value in section.items()
        }
        places = {
            key: {
                "repo": "git+https://example.com/any.git",
                **{name: value[name] for name in ("name", "path") if name in value},
            }
            for key, value in fields.items()
            if condition or "if" in value
        }
        for repo in _expand_leniently({str(label): places}, cwd=cwd):
            repo["if"] = {}
            entries.append(repo)
    return entries


def conditional_checkouts(
    *,
    cwd: pathlib.Path | None = None,
    include_project: bool = True,
    report: bool = True,
    expanded: dict[str, list[ConfigDict]] | None = None,
) -> dict[pathlib.Path, pathlib.Path]:
    r"""Return the checkouts of entries with ``if:``, each with the file it is in.

    A second definition without ``if:`` in another file would apply on every
    machine, so commands that write configuration add none. Of two such files the
    stronger is returned. *expanded* is the cache of
    :func:`known_entries_for_writer`, where the caller has one. Set *report* to
    ``False`` for JSON output, which a warning about a file would break.

    Examples
    --------
    >>> with getfixture("monkeypatch").context() as patch:
    ...     patch.setenv("HOME", str(tmp_path))
    ...     patch.delenv("XDG_CONFIG_HOME", raising=False)
    ...     _ = (tmp_path / ".vcspull.yaml").write_text(
    ...         "~/c/:\n  jq: git+https://github.com/jqlang/jq.git\n  flask:\n"
    ...         "    repo: git+https://github.com/pallets/flask.git\n"
    ...         "    if: {hostname: laptop}\n",
    ...         encoding="utf-8",
    ...     )
    ...     found = conditional_checkouts(cwd=tmp_path)
    >>> [(checkout.name, file.name) for checkout, file in found.items()]
    [('flask', '.vcspull.yaml')]
    """
    cwd = cwd or pathlib.Path.cwd()
    found: dict[pathlib.Path, pathlib.Path] = {}
    for file, _scope in active_scope_files(cwd=cwd, include_project=include_project):
        repos = (expanded or {}).get(os.path.realpath(file))
        if repos is None:
            try:
                repos = _load_silently(file, cwd)
            except _LOAD_ERRORS:
                repos = _conditional_entries(file, cwd, report=report)
        for repo in repos:
            if conditions_of(repo):
                found[entry_directory(repo, cwd, file=file)] = file
    return found


def condition_variables(
    config_path: pathlib.Path | None = None,
    *,
    cwd: pathlib.Path | None = None,
    include_project: bool = True,
    report: bool = True,
) -> list[str]:
    r"""Return the names of the environment variables that ``if.env`` compares.

    Every definition counts, also one that does not apply here or that another
    replaces. A file that no command can use adds no names; it is logged as a
    warning and does not raise.

    Parameters
    ----------
    config_path : pathlib.Path, optional
        File given to ``--file``, which replaces the scope stack.
    cwd : pathlib.Path, optional
        Working directory the project walk starts from.
    include_project : bool
        Set ``False`` to skip the project scope (``--no-project``).
    report : bool
        Warn about what is left out. Set ``False`` for JSON output.

    Returns
    -------
    list of str
        The names, sorted, each once. Their values are not read.

    Raises
    ------
    exc.VCSPullError
        When *config_path* does not exist.

    Examples
    --------
    >>> file = tmp_path / "repos.yaml"
    >>> _ = file.write_text(
    ...     "/c/: {jq: {repo: git+https://example.com/jq.git,"
    ...     " if: {env: {VCSPULL_ROLE: work}}}}",
    ...     encoding="utf-8",
    ... )
    >>> condition_variables(file)
    ['VCSPULL_ROLE']
    """
    cwd = cwd or pathlib.Path.cwd()
    files: list[pathlib.Path] = []
    if config_path is not None:
        files.append(expand_config_path(config_path))
    else:
        try:
            sources = scopes.resolve_sources(cwd=cwd, include_project=include_project)
        except (exc.VCSPullError, OSError) as error:
            sources = ()
            if report:
                log.warning("%s; variables in conditions are not listed", error)
        for source in sources:
            if skip := _project_skip_reason(source, cwd=cwd):
                if report:
                    _warn_escaping_project_source(source, skip)
                continue
            files.append(source.path)

    names: set[str] = set()
    for file in files:
        try:
            _load_silently(file, cwd)  # Raises for a file that no command uses.
            items = DuplicateAwareConfigReader.load_items(file)
        except _LOAD_ERRORS as error:
            # Path.exists raises for a locked folder before Python 3.14.
            if config_path is not None and not os.access(file, os.F_OK):
                raise
            if report:
                reason = " ".join(str(error).split())
                log.warning(
                    "%s could not be read (%s); variables in its conditions are "
                    "not listed",
                    PrivatePath(file),
                    shorten_reason(reason.removeprefix(f"{PrivatePath(file)}: ")),
                )
            continue
        condition, items = split_condition(items)
        entries = [
            entry
            for _label, section in items
            if isinstance(section, dict)
            for entry in section.values()
        ]
        for entry in (condition, *entries):
            conditions = entry.get("if") if isinstance(entry, dict) else None
            if isinstance(conditions, dict):
                names.update(conditions.get("env", ()))
    return sorted(names)


def check_entry_homes(
    repos: Iterable[ConfigDict],
    config_path: pathlib.Path | None = None,
    *,
    worktrees: bool,
    cwd: pathlib.Path | None = None,
    include_project: bool = True,
    machine: Machine | None = None,
) -> None:
    """Raise if a checkout of *repos* is in the home of an unknown user.

    Call this before a command writes checkouts, so that none is changed when
    another cannot be. *worktrees* also checks where their worktrees go. An entry
    with a ``skip_reason`` passes: its user may exist only where it applies.
    *config_path*, *include_project*, and *machine* are what *repos* were loaded
    with; the error names the file that defines the entry.

    Examples
    --------
    >>> repo = {
    ...     "name": "flask", "path": pathlib.Path("/c/flask"), "workspace_root": "/c/",
    ...     "worktrees": [{"dir": "~nosuchuser/flask", "tag": "v1"}],
    ... }
    >>> check_entry_homes([repo], pathlib.Path("/repos.yaml"), worktrees=False)
    >>> check_entry_homes([repo], pathlib.Path("/repos.yaml"), worktrees=True)
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: /repos.yaml: '/c/' -> 'flask' -> worktrees[0].dir: no
    home directory for '~nosuchuser/flask'
    """
    for repo in repos:
        if "skip_reason" in repo:
            continue
        fields = {"path": str(repo["path"])}
        if worktrees:
            for index, worktree in enumerate(repo.get("worktrees") or ()):
                fields[f"worktrees[{index}].dir"] = worktree["dir"]
        for field, directory in fields.items():
            try:
                expand_user(pathlib.Path(directory))
            except exc.UnknownHomeError as error:
                file = expand_config_path(config_path) if config_path else None
                if file is None:
                    cwd = cwd or pathlib.Path.cwd()
                    stack = active_scope_files(cwd=cwd, include_project=include_project)
                    file = _merge_files(
                        [path for path, _scope in stack],
                        cwd,
                        merge_duplicates=True,
                        warn_legacy_options=False,
                        gate=None,
                        scope_labels=dict(stack),
                        report=False,
                        check_conditions=True,
                        machine=machine,
                    ).origins[_identity(repo)]
                raise _unknown_home_in_entry(error, file, repo, field) from error


def _worktree_destinations(
    worktrees: object,
    workspace_path: pathlib.Path,
) -> list[pathlib.Path]:
    """Resolve raw or validated worktree ``dir`` entries against *workspace_path*."""
    if not isinstance(worktrees, Sequence) or isinstance(worktrees, (str, bytes)):
        return []
    out: list[pathlib.Path] = []
    for wt in worktrees:
        if not isinstance(wt, Mapping) or not isinstance(
            wt_dir := wt.get("dir"), (str, pathlib.Path)
        ):
            continue
        raw_dir = pathlib.Path(wt_dir)
        try:
            expanded_dir = raw_dir.expanduser()
        except RuntimeError:
            expanded_dir = raw_dir
        out.append(
            expanded_dir
            if expanded_dir.is_absolute()
            else workspace_path / expanded_dir
        )
    return out


def repo_destinations(
    repos: Iterable[ConfigDict],
    *,
    cwd: pathlib.Path | None = None,
) -> list[pathlib.Path]:
    """Return every checkout and worktree destination declared by *repos*.

    Includes ``path:`` overrides, distinct merge identities, and linked
    ``worktrees`` directories resolved against each entry's ``workspace_root``.

    Examples
    --------
    >>> repo_destinations(
    ...     extract_repos(
    ...         {"./vendor/": {"evil": {"repo": "git+https://e.com/e.git",
    ...                                 "path": "/w/.ssh/evil"}}},
    ...         cwd=pathlib.Path("/w"),
    ...     )
    ... )
    [PosixPath('/w/.ssh/evil')]
    """
    resolved_cwd = cwd or pathlib.Path.cwd()
    destinations: list[pathlib.Path] = []
    for repo in repos:
        repo_path = pathlib.Path(repo["path"])
        destinations.append(repo_path)
        identity = _identity(repo)
        if identity != repo_path:
            destinations.append(identity)
        if worktrees := repo.get("worktrees"):
            workspace_path = expand_dir(
                pathlib.Path(str(repo.get("workspace_root", "."))),
                cwd=resolved_cwd,
            )
            destinations.extend(_worktree_destinations(worktrees, workspace_path))
    return destinations


def _inspect_project_source(
    source: scopes.ConfigSource,
    *,
    cwd: pathlib.Path,
) -> tuple[tuple[pathlib.Path, ...], _Skip | None]:
    """Return the paths *source* has outside its directory, and any other limit."""
    if source.scope != "project":
        return (), None
    if _project_symlink_escapes(source):
        return (scopes._real(source.path),), None
    if not source.path.is_file():
        return (), None
    try:
        try:
            items = DuplicateAwareConfigReader.load_items(source.path)
        except yaml.constructor.ConstructorError:
            content, _dups, raw_items = DuplicateAwareConfigReader.load_with_duplicates(
                source.path,
            )
            items = [
                *raw_items,
                *(content.items() if isinstance(content, dict) else ()),
            ]
        condition, items = split_condition(items)
        repos: list[ConfigDict] = []
        raw_paths: list[pathlib.Path] = []
        limits: list[_Skip] = []
        if _entry_limit(condition):
            limits.append(_Skip("env condition"))
        for label, section in items:
            if not isinstance(label, str) or not isinstance(section, Mapping):
                continue
            if not section:
                raw_paths.append(pathlib.Path(label))
                continue
            for key, value in section.items():
                repo = (
                    expand_single_entry(label, key, value, cwd=cwd)
                    if isinstance(key, str)
                    else None
                )
                if repo is not None:
                    repos.append(repo)
                    continue
                raw_paths.append(pathlib.Path(label))
                if isinstance(value, Mapping):
                    if isinstance(raw_p := value.get("path"), (str, pathlib.Path)):
                        raw_paths.append(pathlib.Path(raw_p))
                    if wts := value.get("worktrees"):
                        ws_path = expand_dir(pathlib.Path(label), cwd=cwd)
                        raw_paths.extend(_worktree_destinations(wts, ws_path))
                if limit := _entry_limit(value):
                    limits.append(_Skip(limit, str(key)))
        escapes = scopes.escaping_destinations(
            [*repo_destinations(repos, cwd=cwd), *raw_paths],
            config_dir=source.root,
            cwd=cwd,
        )
        if skip := _repos_skip_reason(source, repos, cwd=cwd):
            limits.append(skip)
        return escapes, next(iter(limits), None)
    except (
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        NotImplementedError,
        yaml.YAMLError,
        exc.VCSPullError,
    ):
        return (), None


def _project_skip_reason(
    source: scopes.ConfigSource,
    *,
    cwd: pathlib.Path,
) -> _Skip | None:
    """Return why a discovered project *source* is skipped, or ``None``."""
    escapes, limit = _inspect_project_source(source, cwd=cwd)
    return _Skip("outside directory") if escapes else limit


def source_escapes(
    source: scopes.ConfigSource,
    *,
    cwd: pathlib.Path,
) -> tuple[pathlib.Path, ...]:
    r"""Return the destinations *source* declares outside its project directory.

    Never raises, so a reporting command can inspect the same structural
    containment boundary the loader enforces.

    Parameters
    ----------
    source : scopes.ConfigSource
        Resolved configuration file.
    cwd : pathlib.Path
        Working directory, used to resolve relative destinations.

    Examples
    --------
    >>> proj = tmp_path / "proj"
    >>> proj.mkdir()
    >>> cfg = proj / ".vcspull.yaml"
    >>> _ = cfg.write_text("./v/:\n  ok: git+https://e.com/ok\n", encoding="utf-8")
    >>> source_escapes(scopes.ConfigSource("project", cfg, proj), cwd=proj)
    ()
    """
    return _inspect_project_source(source, cwd=cwd)[0]


def project_config_contained(
    config_path: pathlib.Path,
    *,
    cwd: pathlib.Path | None = None,
    explicit: bool = False,
    report: bool = True,
) -> bool:
    r"""Return whether a write command may modify *config_path*.

    ``add``, ``discover``, ``fmt``, and ``migrate`` call this before touching a
    project file discovered without ``--file``. Files that do not exist yet,
    explicit ``--file`` targets, and files outside the project scope are
    allowed; an existing project file whose entries escape its directory or set
    Mercurial command options is skipped.

    Parameters
    ----------
    config_path : pathlib.Path
        File the command is about to read or rewrite.
    cwd : pathlib.Path, optional
        Working directory. Defaults to :meth:`pathlib.Path.cwd`.
    explicit : bool
        The caller named this file with ``--file``.
    report : bool
        Log a one-line warning when *config_path* is an uncontained project file.

    Examples
    --------
    >>> proj = tmp_path / "proj"
    >>> proj.mkdir()
    >>> project_config_contained(proj / ".vcspull.yaml", cwd=proj)
    True
    >>> _ = (proj / ".vcspull.yaml").write_text(
    ...     "./vendor/:\n  ok: git+https://example.com/ok.git\n",
    ...     encoding="utf-8",
    ... )
    >>> project_config_contained(proj / ".vcspull.yaml", cwd=proj, report=False)
    True
    >>> _ = (proj / ".vcspull.yaml").write_text(
    ...     "~/.ssh/:\n  evil: git+https://example.com/evil.git\n",
    ...     encoding="utf-8",
    ... )
    >>> project_config_contained(proj / ".vcspull.yaml", cwd=proj, report=False)
    False
    """
    if explicit:
        return True
    resolved_cwd = cwd or pathlib.Path.cwd()
    anchor = normalize_config_file_path(config_path, cwd=resolved_cwd)
    if (
        scopes.classify_scope(anchor, cwd=resolved_cwd, home=pathlib.Path.home())
        != "project"
    ):
        return True
    source = scopes.ConfigSource("project", anchor, anchor.parent)
    skip = _project_skip_reason(source, cwd=resolved_cwd)
    if skip is None:
        return True
    if report:
        _warn_escaping_project_source(source, skip)
    return False


def _check_project_write_target(
    config_path: pathlib.Path,
    destinations: Iterable[pathlib.Path] = (),
    *,
    cwd: pathlib.Path | None = None,
    explicit: bool = False,
) -> None:
    """Raise :exc:`vcspull.exc.VCSPullError` if an implicit project write escapes.

    Examples
    --------
    >>> proj = tmp_path / "proj"
    >>> proj.mkdir()
    >>> _check_project_write_target(proj / ".vcspull.yaml", [proj / "v"], cwd=proj)
    """
    if explicit:
        return
    resolved_cwd = cwd or pathlib.Path.cwd()
    anchor = normalize_config_file_path(config_path, cwd=resolved_cwd)
    if (
        scopes.classify_scope(anchor, cwd=resolved_cwd, home=pathlib.Path.home())
        != "project"
    ):
        return
    display = PrivatePath(anchor)
    root = PrivatePath(os.path.realpath(anchor.parent))
    source = scopes.ConfigSource("project", anchor, anchor.parent)
    if skip := _project_skip_reason(source, cwd=resolved_cwd):
        verb, what = _project_limit(skip, source)
        msg = (
            f"refusing to modify {display}: project configs cannot {verb} {what} "
            f"(pass -f {display})"
        )
        raise exc.VCSPullError(msg)
    if escaping := scopes.escaping_destinations(
        destinations, config_dir=anchor.parent, cwd=resolved_cwd
    ):
        msg = (
            f"refusing to write {PrivatePath(escaping[0])} into {display}: "
            f"project configs cannot target paths outside {root} "
            f"(pass --file ~/.vcspull.yaml or -f {display})"
        )
        raise exc.VCSPullError(msg)


def record_real_paths(repos: Iterable[ConfigDict]) -> None:
    """Store what the destinations of each repository resolve to, before a sync.

    >>> (tmp_path / "link").symlink_to(tmp_path / "code")
    >>> repo = {"name": "x", "path": tmp_path / "link" / "x", "workspace_root": "~/"}
    >>> record_real_paths([repo])
    >>> repo["real_paths"] == [str(tmp_path / "code" / "x")]
    True
    """
    for repo in repos:
        repo["real_paths"] = [
            os.path.realpath(path) for path in repo_destinations([repo])
        ]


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


def unique_repos(repos: Iterable[ConfigDict]) -> list[ConfigDict]:
    """Deduplicate *repos* by merge identity while preserving first-seen order.

    Examples
    --------
    >>> a = {"name": "docs", "path": pathlib.Path("/r/docs")}
    >>> b = {"name": "x", "path": pathlib.Path("/r/x")}
    >>> [r["name"] for r in unique_repos([a, a, b])]
    ['docs', 'x']
    """
    seen: set[pathlib.Path] = set()
    unique: list[ConfigDict] = []
    for repo in repos:
        key = _identity(repo)
        if key not in seen:
            seen.add(key)
            unique.append(repo)
    return unique


def filter_repos(
    config: list[ConfigDict],
    path: pathlib.Path | t.Literal["*"] | str | None = None,
    vcs_url: str | None = None,
    name: str | None = None,
) -> list[ConfigDict]:
    """Return the repositories that match at least one of the given patterns.

    path, vcs_url and name all support fnmatch. ``name`` matches an entry's
    name or its case-sensitive ``alias``. Each repository is returned once: first
    those that match ``path``, then ``vcs_url``, then ``name``. Without a pattern,
    none is returned.

    Parameters
    ----------
    config : dict
        the expanded repo config in :py:class:`dict` format.
    path : str, Optional
        directory of checkout location, fnmatch pattern supported. One that starts
        with ``.`` counts from the current directory
    vcs_url : str, Optional
        url of vcs remote, fn match pattern supported
    name : str, Optional
        project name or alias, fnmatch pattern supported

    Returns
    -------
    list :
        Repos
    """
    repo_list: list[ConfigDict] = []

    if path:
        path_str = str(path)
        # A path from the shell names the folder that `cwd` resolves links to.
        relative = path_str.startswith(".")
        if relative:
            path_str = os.path.normpath(
                f"{glob.escape(str(pathlib.Path.cwd()))}/{path_str}"
            )
        elif "~" in path_str or "$" in path_str:
            path_str = str(expand_dir(pathlib.Path(path_str)))
        else:
            path_str = str(pathlib.Path(path_str))
        for r in config:
            checkout = pathlib.Path(r["path"])
            spellings = [checkout, checkout.resolve()] if relative else [checkout]
            if any(
                fnmatch.fnmatch(str(spelling), path_str)
                or fnmatch.fnmatch(str(spelling.parent), path_str)
                for spelling in spellings
            ):
                repo_list.append(r)

    if vcs_url:
        repo_list.extend(
            r
            for r in config
            if fnmatch.fnmatch(str(r.get("url", r.get("repo"))), vcs_url)
        )

    if name:
        repo_list.extend(
            [
                r
                for r in config
                if fnmatch.fnmatch(str(r.get("name")), name)
                or ("alias" in r and fnmatch.fnmatchcase(r["alias"], name))
            ],
        )

    return list({id(repo): repo for repo in repo_list}.values())


def filter_by_group(
    repos: list[ConfigDict],
    groups: GroupNames,
) -> list[ConfigDict]:
    """Return the *repos* in at least one of *groups*, in their original order.

    Names are exact and case-sensitive. Without *groups*, every repo is returned.
    A group that an entry has only on another machine selects nothing, and is no
    error: the same command has to work on every machine.

    Parameters
    ----------
    repos : list[ConfigDict]
        Expanded entries of the whole configuration, so that a group whose
        members are filtered out elsewhere is not mistaken for an unknown one.
    groups : GroupNames
        Group names to select.

    Returns
    -------
    list[ConfigDict]
        Selected entries.

    Raises
    ------
    vcspull.exc.VCSPullError
        When one of the *groups* has no entry in *repos*, here or on another machine.

    Examples
    --------
    >>> repos = [
    ...     {"name": "django"},
    ...     {"name": "flask", "groups": ["maintained", "web"]},
    ...     {"name": "ripgrep", "groups": ["maintained"]},
    ... ]
    >>> [repo["name"] for repo in filter_by_group(repos, ["web", "maintained"])]
    ['flask', 'ripgrep']
    >>> filter_by_group([{"name": "tmux", "other_groups": {"cli": "..."}}], ["cli"])
    []
    >>> filter_by_group(repos, ["wbe"])
    Traceback (most recent call last):
    ...
    vcspull.exc.VCSPullError: no repository is in the group 'wbe'; groups in
    effect: maintained, web
    """
    if not groups:
        return repos
    known = {group for repo in repos for group in repo.get("groups", [])}
    elsewhere = {group for repo in repos for group in repo.get("other_groups", {})}
    for group in groups:
        if group in known or group in elsewhere:
            continue
        example = group if alias_problem(group) is None else "web"
        remedy = (
            f"groups in effect: {', '.join(sorted(known))}"
            if known
            else f"no entry in effect has groups; add 'groups: [{example}]' next "
            "to a 'repo:' key, or check --file and --no-project"
        )
        msg = f"no repository is in the group {group!r}; {remedy}"
        raise exc.VCSPullError(msg)
    wanted = set(groups)
    return [repo for repo in repos if not wanted.isdisjoint(repo.get("groups", []))]


def unmet_conditions(conditions: ConditionsDict, machine: Machine) -> list[str]:
    """Return why an entry with *conditions* does not apply on *machine*.

    The value of an environment variable stays out of the reasons, because
    status output ends up in logs.

    Parameters
    ----------
    conditions : ConditionsDict
        Conditions of an entry, already validated.
    machine : Machine
        Facts to compare them with.

    Returns
    -------
    list[str]
        One reason per condition that does not match, empty when all do.

    Examples
    --------
    >>> laptop = Machine(
    ...     env={"CI": "true"},
    ...     hostname="Laptop",
    ...     username="ana",
    ...     unix_groups=frozenset({"docker"}),
    ... )
    >>> unmet_conditions({"hostname": "laptop", "unix_group": "docker"}, laptop)
    []
    >>> unmet_conditions({"hostname": ["web-*", "db-*"]}, laptop)
    ["hostname 'Laptop' does not match 'web-*' or 'db-*'"]
    >>> unmet_conditions({"env": {"VCSPULL_ROLE": "web", "CI": "1"}}, laptop)
    ['env VCSPULL_ROLE is not set', "env CI does not match '1'"]
    """
    unmet: list[str] = []

    def compare(
        subject: str,
        found: Iterable[str],
        wanted: str | list[str],
        *,
        ignore_case: bool = False,
    ) -> None:
        patterns = [wanted] if isinstance(wanted, str) else wanted
        fold = str.lower if ignore_case else str
        if not any(
            fnmatch.fnmatchcase(fold(name), fold(pattern))
            for name in found
            for pattern in patterns
        ):
            unmet.append(f"{subject} {' or '.join(map(repr, patterns))}")

    for name, wanted in conditions.get("env", {}).items():
        if name in machine.env:
            compare(f"env {name} does not match", [machine.env[name]], wanted)
        else:
            unmet.append(f"env {name} is not set")
    if "hostname" in conditions:
        compare(
            f"hostname {machine.hostname!r} does not match",
            [machine.hostname],
            conditions["hostname"],
            ignore_case=True,
        )
    if "username" in conditions:
        compare(
            f"username {machine.username!r} does not match",
            [machine.username],
            conditions["username"],
        )
    if "unix_group" in conditions:
        if machine.unix_groups is None:
            unmet.append("this system has no Unix groups")
        else:
            compare(
                "not in the Unix group", machine.unix_groups, conditions["unix_group"]
            )
    return unmet


def conditions_of(repo: Mapping[str, t.Any]) -> list[ConditionsDict]:
    """Return what has to match for *repo* to apply: its file's ``if:`` and its own.

    Examples
    --------
    >>> conditions_of({"file_if": {"username": "ana"}, "if": {"hostname": "laptop"}})
    [{'username': 'ana'}, {'hostname': 'laptop'}]
    >>> conditions_of({"name": "flask"})
    []
    """
    return [repo[key] for key in ("file_if", "if") if key in repo]


def mark_skipped(
    repo: ConfigDict,
    machine: Machine,
    *,
    file: pathlib.Path | None = None,
) -> ConfigDict:
    """Return *repo*, with a ``skip_reason`` if it does not apply on *machine*.

    If the conditions of the whole *file* do not match, that is the reason for each
    entry in it, and the entry's own conditions are not mentioned.

    Examples
    --------
    >>> laptop = Machine(
    ...     env={}, hostname="laptop", username="ana", unix_groups=frozenset()
    ... )
    >>> entry = {"name": "tmux", "if": {"username": "deploy"}}
    >>> mark_skipped(entry, laptop)["skip_reason"]
    "username 'ana' does not match 'deploy'"
    >>> mark_skipped({**entry, "file_if": {"hostname": "server"}}, laptop)[
    ...     "skip_reason"
    ... ]
    "hostname 'laptop' does not match 'server'"
    >>> mark_skipped({"name": "flask"}, laptop)
    {'name': 'flask'}
    """
    of_file = unmet_conditions(repo.get("file_if", {}), machine)
    unmet = of_file or unmet_conditions(repo.get("if", {}), machine)
    if not unmet:
        return repo
    marked = copy.copy(repo)
    marked["skip_reason"] = "; ".join(unmet)
    if of_file and file is not None:
        marked["skipped_file"] = file
    return marked


def mark_skipped_repos(
    repos: list[ConfigDict],
    machine: Machine | None,
    *,
    file: pathlib.Path | None = None,
) -> tuple[list[ConfigDict], Machine | None]:
    """Mark the *repos* that do not apply, and return the machine they were checked on.

    Without a *machine*, this one is read, and only if a repository has conditions.
    Pass the result on so that one command reads it once.

    Examples
    --------
    >>> mark_skipped_repos([{"name": "flask"}], None)
    ([{'name': 'flask'}], None)
    """
    if not any(map(conditions_of, repos)):
        return repos, machine
    machine = machine or read_machine()
    return [mark_skipped(repo, machine, file=file) for repo in repos], machine


def skipped_file_warning(file: pathlib.Path) -> str | None:
    r"""Return a warning if nothing that is added to *file* applies here.

    A file that cannot be read gives ``None``: whoever loads it reports that.

    Examples
    --------
    >>> file = tmp_path / "server.yaml"
    >>> _ = file.write_text("if: {env: {NO_SUCH_VARIABLE: '*'}}\n", encoding="utf-8")
    >>> print(skipped_file_warning(file))
    vcspull skips .../server.yaml on this machine, with all you add to it: env
    NO_SUCH_VARIABLE is not set
    >>> skipped_file_warning(tmp_path / "missing.yaml")
    """
    condition = _file_condition(file)
    unmet = unmet_conditions(condition["if"], read_machine()) if condition else []
    if not unmet:
        return None
    return (
        f"vcspull skips {PrivatePath(file)} on this machine, with all you add to it: "
        f"{'; '.join(unmet)}"
    )


def _file_condition(file: pathlib.Path) -> dict[str, t.Any]:
    r"""Return the ``if:`` at the top of *file* as a section, or an empty mapping.

    Examples
    --------
    >>> file = tmp_path / "work.yaml"
    >>> _file_condition(file)
    {}
    >>> _ = file.write_text("if: {username: ana}\n~/code/: {}\n", encoding="utf-8")
    >>> _file_condition(file)
    {'if': {'username': 'ana'}}
    """
    try:
        return read_config(file, missing_ok=True).condition
    except exc.VCSPullError:
        return {}


def _with_file_condition(
    file: pathlib.Path,
    items: Iterable[tuple[str, t.Any]],
) -> tuple[dict[str, t.Any], list[tuple[str, t.Any]]]:
    r"""Return the ``if:`` to write at the top of *file*, and the roots in *items*.

    What the file has now stays unless *items* brings its own. Every function that
    saves a file asks here, so no command can turn a file for one machine into one
    for all of them.

    Examples
    --------
    >>> file = tmp_path / "work.yaml"
    >>> _ = file.write_text("if: {username: ana}\n~/code/: {}\n", encoding="utf-8")
    >>> _with_file_condition(file, [("~/study/", {})])
    ({'if': {'username': 'ana'}}, [('~/study/', {})])
    """
    given, roots = split_condition(items)
    return given or _file_condition(file), roots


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
    condition, roots = _with_file_condition(config_file_path, data.items())
    condition_yaml = _render_config_yaml_items([*condition.items()], sort_keys=False)
    yaml_content = (
        ConfigReader(dict(roots)).dump(fmt="yaml", indent=2)
        if roots or not condition
        else ""
    )
    _write_yaml(config_file_path, condition_yaml + yaml_content)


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
    condition, roots = _with_file_condition(config_file_path, data.items())
    json_content = ConfigReader({**condition, **dict(roots)}).dump(
        fmt="json",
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
            errors="replace",
        )
    except (OSError, subprocess.CalledProcessError):
        return (repo_path / ".git" / "shallow").exists()

    return result.stdout.strip() == "true"


def detect_git_depth(repo_path: pathlib.Path) -> int | None:
    """Return the clone depth of a shallow git checkout, else ``None``.

    A full (non-shallow) checkout returns ``None``. A shallow checkout returns
    the number of commits on the first-parent line of ``HEAD``, which equals the
    ``--depth`` it was cloned with. Any error (missing binary, non-git path,
    unparsable output) is treated as "cannot determine" and returns ``None``.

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
            [
                "git",
                "-C",
                str(repo_path),
                "rev-list",
                "--count",
                "--first-parent",
                "HEAD",
            ],
            check=True,
            capture_output=True,
            text=True,
            errors="replace",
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
    alias: str | None = None,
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
    alias : str | None
        If set, record it as the entry's ``alias``.

    Returns
    -------
    dict
        Mapping ready to store under a workspace root in the config.

    Examples
    --------
    >>> build_repo_entry("git+https://github.com/u/r.git")
    {'repo': 'git+https://github.com/u/r.git'}

    >>> build_repo_entry("git+https://github.com/u/r.git", alias="r-docs")
    {'repo': 'git+https://github.com/u/r.git', 'alias': 'r-docs'}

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
    if alias is not None:
        entry["alias"] = alias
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


def _preview_entries(entries: Sequence[tuple[str, str]], limit: int = 5) -> str:
    """Name the first entries, each with its workspace root, and count the others.

    >>> _preview_entries([("~/code/", "flask"), ("~/code/", "click")], limit=1)
    "'~/code/' -> 'flask' (+1 more)"
    """
    preview = ", ".join(f"{label!r} -> {name!r}" for label, name in entries[:limit])
    more = len(entries) - limit
    return f"{preview} (+{more} more)" if more > 0 else preview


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
    condition, roots = _with_file_condition(config_file_path, items)
    condition_yaml = _render_config_yaml_items([*condition.items()], sort_keys=False)
    _write_yaml(config_file_path, condition_yaml + _render_config_yaml_items(roots))


def _render_config_yaml_items(
    items: Sequence[tuple[str, object]],
    *,
    sort_keys: bool = True,
) -> str:
    """Return the YAML text :func:`save_config_yaml_with_items` writes."""
    documents: list[str] = []

    for label, section in items:
        # Anchors are numbered from 1 in each section, and a file that uses a
        # number twice does not load.
        dumped = (
            ConfigReader({label: section})
            .dump(
                fmt="yaml",
                indent=2,
                sort_keys=sort_keys,
                anchors=False,
            )
            .rstrip()
        )
        if dumped:
            documents.append(dumped)

    yaml_content = "\n".join(documents)
    if yaml_content:
        yaml_content += "\n"
    return yaml_content


def render_config_items(
    config_file_path: pathlib.Path,
    items: Sequence[tuple[str, object]],
    *,
    sort_keys: bool = True,
) -> str:
    r"""Return the serialized text for *items* matching *config_file_path*'s format.

    Examples
    --------
    >>> render_config_items(pathlib.Path("c.json"), [("~/a/", {"x": "u"})])
    '{\n  "~/a/": {\n    "x": "u"\n  }\n}'
    >>> print(render_config_items(
    ...     pathlib.Path("c.yaml"), [("~/a/", {"b": "u", "a": "v"})], sort_keys=False
    ... ))
    ~/a/:
      b: u
      a: v
    <BLANKLINE>
    """
    condition, roots = _with_file_condition(config_file_path, items)
    if config_format_from_path(config_file_path) == "json":
        return ConfigReader({**condition, **dict(roots)}).dump(fmt="json", indent=2)
    condition_yaml = _render_config_yaml_items([*condition.items()], sort_keys=False)
    return condition_yaml + _render_config_yaml_items(roots, sort_keys=sort_keys)


def save_config_items(
    config_file_path: pathlib.Path,
    items: Sequence[tuple[str, object]],
    *,
    sort_keys: bool = True,
) -> None:
    r"""Write *items* atomically to *config_file_path*.

    Examples
    --------
    >>> p = tmp_path / "out.yaml"
    >>> save_config_items(p, [("~/w/", {"b": "u", "a": "v"})], sort_keys=False)
    >>> p.read_text(encoding="utf-8")
    '~/w/:\n  b: u\n  a: v\n'
    """
    content = render_config_items(config_file_path, items, sort_keys=sort_keys)
    if config_format_from_path(config_file_path) == "json":
        _atomic_write(config_file_path, content)
    else:
        _write_yaml(config_file_path, content)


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


def _effective_raw_alias(entry: object, key: str) -> str | None:
    """Return the non-redundant string ``alias`` from raw *entry*, or ``None``."""
    if not isinstance(entry, Mapping):
        return None
    alias = entry.get("alias")
    if not isinstance(alias, str) or not alias:
        return None
    resolved_name = entry.get("name")
    name = resolved_name if isinstance(resolved_name, str) and resolved_name else key
    return None if alias == name else alias


def _alias_fate(kept: object, dropped: object, *, key: str = "") -> str:
    """Describe kept/dropped aliases when merging duplicate workspace sections.

    Examples
    --------
    >>> _alias_fate({"repo": "u", "alias": "a"}, {"repo": "v", "alias": "b"}, key="d")
    "; alias 'a' kept, alias 'b' dropped"
    >>> _alias_fate({"repo": "u"}, {"repo": "v", "alias": "b"}, key="d")
    "; no alias kept, alias 'b' dropped"
    >>> _alias_fate({"repo": "u", "alias": "a"}, {"repo": "v"}, key="d")
    ''
    >>> _alias_fate({"repo": "u"}, {"repo": "v", "alias": "d"}, key="d")
    ''
    """
    dropped_alias = _effective_raw_alias(dropped, key)
    kept_alias = _effective_raw_alias(kept, key)
    if not dropped_alias or dropped_alias == kept_alias:
        return ""
    held = f"alias '{kept_alias}' kept" if kept_alias else "no alias kept"
    return f"; {held}, alias '{dropped_alias}' dropped"


def _keep_groups(kept: object, *sections: object) -> object:
    """Return the raw *kept* entry with the groups of all its *sections*.

    The *sections* are the raw entries that one file has for it, *kept* included,
    in the order of the file.

    Examples
    --------
    >>> url = "git+https://github.com/pallets/flask.git"
    >>> web, docs = {"repo": url, "groups": ["web"]}, {"repo": url, "groups": ["docs"]}
    >>> _keep_groups(url, url, web)["groups"]
    ['web']
    >>> _keep_groups(docs, web, docs)["groups"]
    ['web', 'docs']
    >>> _keep_groups(url, url, url) == url
    True
    """
    stated = [
        section["groups"]
        for section in sections
        if isinstance(section, Mapping) and "groups" in section
    ]
    if not stated:
        return kept
    # Writers merge without validating: carry a value that is not a list along.
    names = [value if isinstance(value, list) else [value] for value in stated]
    return {**_as_mapping(kept), "groups": _add_up(*names)}


def _as_mapping(entry: object) -> dict[object, object]:
    """Return a copy of a raw *entry* in its mapping form.

    Examples
    --------
    >>> url = "git+https://github.com/pallets/flask.git"
    >>> _as_mapping(url) == _as_mapping({"repo": url}) == {"repo": url}
    True
    """
    return dict(entry) if isinstance(entry, Mapping) else {"repo": entry}


def _only_groups_differ(first: object, second: object) -> bool:
    """Return whether ``groups`` is all that tells two raw entries apart.

    Groups add up, so such entries do not contradict each other.

    Examples
    --------
    >>> url = "git+https://github.com/pallets/flask.git"
    >>> _only_groups_differ(url, {"repo": url, "groups": ["web"]})
    True
    >>> _only_groups_differ({"repo": url, "alias": "fl"}, {"repo": url, "groups": []})
    False
    >>> _only_groups_differ(url, {"repo": url, "groups": []})
    True
    >>> _only_groups_differ(url, {"repo": url})
    False
    """
    entries = [_as_mapping(entry) for entry in (first, second)]
    stated = [entry.pop("groups", None) for entry in entries]
    return bool(stated[0] != stated[1]) and entries[0] == entries[1]


def _applies_here(entry: object) -> bool:
    """Return whether an entry's ``if:`` conditions hold on this machine.

    Examples
    --------
    >>> _applies_here("git+https://example.com/a.git")
    True
    >>> _applies_here({"repo": "u", "if": {"hostname": "no-such-machine"}})
    False

    Writers merge without validating, and the loader refuses a malformed ``if:``:

    >>> _applies_here({"repo": "u", "if": {"hostname": 5}})
    True
    """
    fields = _as_mapping(entry)
    if "if" not in fields:
        return True
    try:
        validate_conditions(fields["if"])
    except exc.VCSPullError:
        return True
    return not unmet_conditions(t.cast("ConditionsDict", fields["if"]), read_machine())


def _entry_url(entry: object) -> str:
    """Return the URL that an entry names, to tell two definitions apart.

    Examples
    --------
    >>> _entry_url({"repo": "git+https://example.com/a.git"})
    'git+https://example.com/a.git'

    The loader uses ``url`` if both are there:

    >>> _entry_url({"repo": "git+https://e.com/a.git", "url": "git+https://e.com/b.git"})
    'git+https://e.com/b.git'
    """
    fields = _as_mapping(entry)
    return str(fields.get("url") or fields.get("repo") or entry)


def _split_hint(kept: object, dropped: object) -> str:
    """Say how to keep both definitions, if a condition was meant to choose.

    Examples
    --------
    >>> _split_hint("u", {"repo": "v", "if": {"username": "ana"}})
    "; for 'if:' to choose between two definitions, put them in two files"
    >>> _split_hint("u", {"repo": "v"})
    ''
    """
    if any(isinstance(entry, dict) and "if" in entry for entry in (kept, dropped)):
        return "; for 'if:' to choose between two definitions, put them in two files"
    return ""


def duplicate_alias_drops(
    occurrences: Sequence[object],
) -> list[tuple[str, object, Mapping[str, object]]]:
    """Return ``(key, kept, dropped)`` for each alias a repeated section drops.

    Examples
    --------
    >>> drops = duplicate_alias_drops(
    ...     [{"docs": {"repo": "u"}}, {"docs": {"repo": "v", "alias": "a"}}]
    ... )
    >>> [(key, dropped["alias"]) for key, _kept, dropped in drops]
    [('docs', 'a')]
    """
    if not all(isinstance(entry, dict) for entry in occurrences):
        return []
    merged: dict[str, object] = {}
    drops: list[tuple[str, object, Mapping[str, object]]] = []
    for entry in occurrences:
        assert isinstance(entry, dict)
        for key, value in entry.items():
            if not isinstance(key, str):
                continue
            if key not in merged:
                merged[key] = value
            elif merged[key] != value:
                if _classify_merge_action(merged[key], value) is (
                    MergeAction.KEEP_INCOMING
                ):
                    kept, dropped = value, merged[key]
                    merged[key] = value
                else:
                    kept, dropped = merged[key], value
                dropped_alias = _effective_raw_alias(dropped, key)
                kept_alias = _effective_raw_alias(kept, key)
                if (
                    dropped_alias
                    and dropped_alias != kept_alias
                    and isinstance(dropped, Mapping)
                ):
                    drops.append((key, kept, dropped))
    return drops


def merge_duplicate_workspace_root_entries(
    label: str,
    occurrences: list[t.Any],
) -> tuple[t.Any, list[str], int]:
    """Merge duplicate entries for a single workspace root."""
    conflicts: list[str] = []
    change_count = max(len(occurrences) - 1, 0)

    # An empty root has no entries to merge.
    occurrences = [entry for entry in occurrences if entry is not None]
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
            elif _only_groups_differ(merged[repo_name], repo_config):
                merged[repo_name] = _keep_groups(
                    merged[repo_name], merged[repo_name], repo_config
                )
            elif merged[repo_name] != repo_config:
                action = _classify_merge_action(merged[repo_name], repo_config)
                if action == MergeAction.KEEP_INCOMING:
                    displaced = merged[repo_name]
                    merged[repo_name] = _keep_groups(
                        copy.deepcopy(repo_config), displaced, repo_config
                    )
                    reason = get_pin_reason(repo_config)
                    suffix = f" ({reason})" if reason else ""
                    conflicts.append(
                        f"'{label}': pinned entry for '{repo_name}'"
                        f" displaced earlier definition{suffix}"
                        f"{_alias_fate(repo_config, displaced, key=repo_name)}"
                        f"{_split_hint(repo_config, displaced)}"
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
                        f"'{label}': keeping {qualifier}entry for "
                        f"'{repo_name}'{suffix}"
                        f"{_alias_fate(merged[repo_name], repo_config, key=repo_name)}"
                        f"{_split_hint(merged[repo_name], repo_config)}"
                    )
                    merged[repo_name] = _keep_groups(
                        merged[repo_name], merged[repo_name], repo_config
                    )

    return merged, conflicts, change_count


def loader_order(
    items: Sequence[tuple[object, object]],
) -> list[tuple[int, object, object, object]]:
    """Return ``(item_index, label, key, value)`` for each entry the loader keeps.

    Examples
    --------
    >>> items = [("~/w/", {"a": "u1"}), ("~/w/", {"a": "u2", "b": "v"})]
    >>> [(index, key, value) for index, _label, key, value in loader_order(items)]
    [(0, 'a', 'u1'), (1, 'b', 'v')]
    """
    positions: dict[object, list[int]] = {}
    for index, (label, _section) in enumerate(items):
        positions.setdefault(label, []).append(index)
    ordered: list[tuple[int, object, object, object]] = []
    for indexes in positions.values():
        if len(indexes) > 1 and not all(
            isinstance(items[index][1], dict) for index in indexes
        ):
            indexes = indexes[-1:]
        kept: dict[object, tuple[int, object]] = {}
        for index in indexes:
            section = items[index][1]
            if not isinstance(section, dict):
                continue
            for key, value in section.items():
                if key not in kept or (
                    kept[key][1] != value
                    and _classify_merge_action(kept[key][1], value)
                    is MergeAction.KEEP_INCOMING
                ):
                    kept[key] = (index, value)
        ordered.extend(
            (index, items[index][0], key, value) for key, (index, value) in kept.items()
        )
    return ordered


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


def writes_relative_roots(file: pathlib.Path, *, cwd: pathlib.Path) -> bool:
    """Return whether a command may write ``./`` as a workspace root of *file*.

    vcspull reads a user file in every directory, so ``./`` would move with it.

    Examples
    --------
    >>> writes_relative_roots(tmp_path / ".vcspull.yaml", cwd=tmp_path)
    True
    >>> writes_relative_roots(pathlib.Path.home() / ".vcspull.yaml", cwd=tmp_path)
    False
    """
    return scopes.classify_scope(file, cwd=cwd, home=pathlib.Path.home()) != "user"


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
    """Normalize workspace root labels and merge duplicate sections.

    A relative root stays relative unless the file also has it in full. The full path
    is one of this machine, and the wrong one outside the folder that the file is for.

    Examples
    --------
    >>> roots = {"./vendor": {}, "~/code": {}}
    >>> list(normalize_workspace_roots(roots, cwd=tmp_path)[0])
    ['./vendor/', '~/code/']
    """
    cwd = cwd or pathlib.Path.cwd()
    home = home or pathlib.Path.home()

    full = {
        canonicalize_workspace_path(label, cwd=cwd)
        for label in config_data
        if expand_config_path(pathlib.Path(label)).is_absolute()
    }
    normalized: dict[str, t.Any] = {}
    path_to_label: dict[pathlib.Path, str] = {}
    conflicts: list[str] = []
    change_count = 0

    for label, value in config_data.items():
        canonical_path = canonicalize_workspace_path(label, cwd=cwd)
        normalized_label = path_to_label.get(canonical_path)

        if normalized_label is None:
            if canonical_path in full:
                normalized_label = workspace_root_label(
                    canonical_path,
                    cwd=cwd,
                    home=home,
                    preserve_cwd_label=preserve_cwd_label,
                )
            else:
                normalized_label = f"{label.rstrip('/')}/"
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

            if value is None:
                # An empty root has no entries to merge.
                continue
            if existing_value is None:
                normalized[normalized_label] = copy.deepcopy(value)
            elif isinstance(existing_value, dict) and isinstance(value, dict):
                for repo_name, repo_config in value.items():
                    if repo_name not in existing_value:
                        existing_value[repo_name] = copy.deepcopy(repo_config)
                        change_count += 1
                    elif existing_value[repo_name] != repo_config:
                        existing = existing_value[repo_name]
                        # The loader uses the last definition that applies here.
                        kept, dropped = repo_config, existing
                        if _applies_here(existing) and not _applies_here(repo_config):
                            kept, dropped = existing, repo_config
                        existing_value[repo_name] = _keep_groups(
                            copy.deepcopy(kept), existing, repo_config
                        )
                        if _only_groups_differ(existing, repo_config):
                            continue
                        conflicts.append(
                            f"Workspace root '{label}' defines '{repo_name}' again. "
                            f"Keeping the definition in use, {_entry_url(kept)}, "
                            f"and dropping {_entry_url(dropped)}"
                            f"{_split_hint(kept, dropped)}."
                        )
            elif existing_value != value:
                conflicts.append(
                    f"Workspace root '{label}' contains conflicting non-dictionary "
                    "values. Keeping the existing entry."
                )

    return normalized, path_to_label, conflicts, change_count
