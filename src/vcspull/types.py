"""Typings for vcspull.

Configuration Object Graph
--------------------------

The user-facing ``.vcspull.yaml`` maps *workspace roots* (parent directories)
to named repositories.  For example::

    ~/study/c:
      cpython:
        repo: git+https://github.com/python/cpython.git
      tmux:
        repo: git+https://github.com/tmux/tmux.git

    ~/work/js:
      react:
        repo: https://github.com/facebook/react.git
      vite:
        repo: https://github.com/vitejs/vite.git

In Python we model this as:

``WorkspaceRoot`` - Mapping of repository name to its configuration
``WorkspaceRoots`` - Mapping of workspace root path to ``WorkspaceRoot``

When the configuration is parsed we preserve the original key string, but
``WorkspaceRoot`` terminology is used consistently across the codebase.
"""

from __future__ import annotations

import collections.abc
import enum
import pathlib
import typing as t

if t.TYPE_CHECKING:
    from libvcs._internal.types import StrPath, VCSLiteral
    from libvcs.sync.git import GitSyncRemoteDict


class ConfigStyle(enum.Enum):
    """Output style for repository entries in vcspull configuration files.

    Examples
    --------
    >>> from vcspull.types import ConfigStyle
    >>> ConfigStyle("concise")
    <ConfigStyle.CONCISE: 'concise'>
    >>> ConfigStyle.STANDARD.value
    'standard'
    """

    CONCISE = "concise"
    STANDARD = "standard"
    VERBOSE = "verbose"


YamlScalar: t.TypeAlias = str | int | float | bool | pathlib.Path | None
YamlValue: t.TypeAlias = (
    YamlScalar
    | collections.abc.Mapping[str, "YamlValue"]
    | list["YamlValue"]
    | list[str]
)
RawRepoEntry: t.TypeAlias = str | dict[str, YamlValue]


class GitFilterBlobNoneDict(t.TypedDict):
    """``{kind: blob:none}``: omit all file contents."""

    kind: t.Literal["blob:none"]


class GitFilterBlobLimitDict(t.TypedDict):
    """``{kind: blob:limit, limit: ...}``: omit files of ``limit`` or larger."""

    kind: t.Literal["blob:limit"]

    limit: int | str
    """Byte count, or a count with a ``k``/``m``/``g`` suffix such as ``"1m"``."""


class GitFilterTreeDict(t.TypedDict):
    """``{kind: tree, depth: ...}``: omit trees and files ``depth`` or deeper."""

    kind: t.Literal["tree"]

    depth: int
    """Tree depth, ``0`` or more."""


class GitFilterObjectTypeDict(t.TypedDict):
    """``{kind: object:type, type: ...}``: keep one object type."""

    kind: t.Literal["object:type"]

    type: t.Literal["blob", "tree", "commit", "tag"]
    """Object type to keep."""


class GitFilterSparseOidDict(t.TypedDict):
    """``{kind: sparse:oid, oid: ...}``: keep files a sparse-checkout spec keeps."""

    kind: t.Literal["sparse:oid"]

    oid: str
    """Blob holding the sparse-checkout spec, such as ``HEAD:.sparse``."""


class GitFilterAutoDict(t.TypedDict):
    """``{kind: auto}``: use the filter the server suggests (Git 2.54+)."""

    kind: t.Literal["auto"]


class GitFilterCombineDict(t.TypedDict):
    """``{kind: combine, filters: [...]}``: apply every listed filter."""

    kind: t.Literal["combine"]

    filters: list[GitFilterEntry]
    """One or more filters."""


GitFilterMappingDict: t.TypeAlias = (
    GitFilterBlobNoneDict
    | GitFilterBlobLimitDict
    | GitFilterTreeDict
    | GitFilterObjectTypeDict
    | GitFilterSparseOidDict
    | GitFilterAutoDict
    | GitFilterCombineDict
)
"""Partial-clone filter written as a mapping, tagged by ``kind``."""

GitFilterEntry: t.TypeAlias = str | GitFilterMappingDict | list[t.Any]
"""Single partial-clone filter spec string, mapping, or nested list."""

GitFilterValue: t.TypeAlias = GitFilterEntry | None
"""Optional ``git.filter`` value accepted in serialized configuration."""


class GitOptionsDict(t.TypedDict, total=False):
    """Git clone and transport options, matching ``libvcs.GitOptions``."""

    depth: int | None
    """Positive commit history depth for initial clones and submodules."""

    filter: GitFilterValue
    """Partial-clone object filter spec, mapping, or filter list."""

    tls_verify: bool
    """Verify TLS certificates on HTTPS remotes (default ``True``)."""


class HgOptionsDict(t.TypedDict, total=False):
    """Mercurial clone and transport options, matching ``libvcs.HgOptions``."""

    ssh: str | None
    """SSH command passed to Mercurial network operations."""

    remote_cmd: str | None
    """Remote ``hg`` command invoked on the server."""

    pull: bool
    """Use pull protocol instead of fast hardlink cloning."""

    stream: bool
    """Clone with uncompressed streaming data transfer."""

    tls_verify: bool
    """Verify TLS certificates on HTTPS remotes (default ``True``)."""


class SvnOptionsDict(t.TypedDict, total=False):
    """Subversion checkout and transport options, matching ``libvcs.SvnOptions``."""

    username: str | None
    """Subversion authentication username."""

    password: str | None
    """Subversion authentication password."""

    depth: t.Literal["empty", "files", "immediates", "infinity"] | None
    """Working-copy ambient depth sticky scope."""

    trust_server_cert: bool
    """Accept unknown SSL server certificates without prompting."""

    ignore_externals: bool
    """Omit ``svn:externals`` definitions during checkout and update."""


class SyncPolicyDict(t.TypedDict, total=False):
    """Policy for configured-target drift and uncommitted changes."""

    drift: t.Literal["keep", "follow", "warn"]
    """Keep the current ref, follow the configured target, or report drift."""

    dirty: t.Literal["abort", "preserve", "discard"]
    """Abort on local changes, preserve them, or discard with confirmation."""


class WorkingCopyConfigDict(t.TypedDict, total=False):
    """Exactly one native target, with an optional fetch remote and sync policy."""

    branch: str
    """Named branch to follow."""

    tag: str
    """Named tag to check out without following a branch."""

    commit: str
    """Commit or changeset to check out without following a branch."""

    rev: str | int
    """Native revision expression, including a numeric Subversion revision."""

    remote: str
    """Fetch source alias, independent of the configured push URL."""

    sync: SyncPolicyDict
    """Drift and dirty-state policy for this checkout."""


class _WorktreeConfigDictRequired(t.TypedDict):
    """Configuration for a single git worktree.

    Worktrees allow checking out multiple branches/tags/commits of a repository
    simultaneously in separate directories.

    Exactly one of ``tag``, ``branch``, ``commit``, or ``rev`` must be specified.

    Examples
    --------
    Tag worktree (immutable, detached HEAD)::

        {"dir": "../myproject-v1.0", "tag": "v1.0.0"}

    Branch worktree (updatable)::

        {"dir": "../myproject-dev", "branch": "develop"}

    Commit worktree (immutable, detached HEAD)::

        {"dir": "../myproject-abc", "commit": "abc123"}
    """

    dir: str
    """Path for the worktree (relative to workspace root or absolute)."""


class _WorktreeConfigDictOptional(WorkingCopyConfigDict, total=False):
    """Optional configuration for a single git worktree."""

    detach: bool
    """Force detached HEAD. Default: True for tag/commit, False for branch."""

    lock: bool
    """Lock the worktree to prevent accidental removal."""

    lock_reason: str
    """Reason for locking. If provided, implies lock=True."""


class WorktreeConfigDict(
    _WorktreeConfigDictRequired,
    _WorktreeConfigDictOptional,
):
    """Configuration for a single git worktree."""


RepoPinDict = t.TypedDict(
    "RepoPinDict",
    {
        "add": bool,
        "discover": bool,
        "fmt": bool,
        "import": bool,
        "merge": bool,
    },
    total=False,
)
"""Per-operation pin flags for a repository entry.

Unspecified keys default to ``False`` (not pinned).

Note: Distinct from ``WorktreeConfigDict.lock`` which prevents git worktree
removal at the filesystem level. ``RepoPinDict`` controls vcspull config
mutation policy only.

Examples
--------
Pin only import::

    pin:
      import: true

Pin import and fmt::

    pin:
      import: true
      fmt: true
"""


class RepoOptionsDict(t.TypedDict, total=False):
    """Legacy tuning and entry policy accepted by the migration reader.

    Use ``working_copy``, the backend block, and entry-level pin fields in
    new configurations. ``vcspull migrate`` rewrites these legacy keys.
    """

    rev: str | int | None
    """Commit, tag, or branch to check out on sync (libvcs ``rev``).

    Distinct from ``pin``, which guards config mutation rather than pinning a
    git ref.
    """

    shallow: bool | None
    """If ``True``, clone with ``--depth 1`` on sync (``git.depth: 1``).

    Sugar for ``depth: 1``; ``depth`` wins when both are set.
    """

    depth: int | None
    """Clone with history truncated to ``depth`` commits (``git.depth``).

    Takes precedence over ``shallow``.
    """

    pin: bool | RepoPinDict
    """``True`` pins all ops; a mapping pins specific ops only.

    Unspecified keys in the mapping default to ``False`` (not pinned).
    """

    allow_overwrite: bool
    """If ``False``, shorthand for ``pin: {import: true}``.

    Pins only the import operation.
    """

    pin_reason: str | None
    """Human-readable reason shown in log output when an op is skipped due to pin."""


class RemoteURLsDict(t.TypedDict):
    """Separate fetch and push addresses for a configured remote."""

    fetch_url: str
    """Address used to fetch repository history."""
    push_url: str
    """Address used for pushes, independent of the fetch address."""


class ConditionsDict(t.TypedDict, total=False):
    """Conditions the current machine must meet; every key given must match.

    A value is one pattern or a list of them, any of which may match. Patterns
    are the globs of Python's ``fnmatch`` module and cover the whole value.
    """

    env: dict[str, str | list[str]]
    """Environment variables and their values. An unset variable never matches."""
    hostname: str | list[str]
    """Name of the machine, compared without regard to case."""
    username: str | list[str]
    """Name of the user running vcspull."""
    unix_group: str | list[str]
    """Unix group the user belongs to. Never matches on Windows."""


# ``if`` is a keyword, so a class body cannot declare it as a field.
_IfDict = t.TypedDict("_IfDict", {"if": ConditionsDict}, total=False)


class RepoEntryDict(_IfDict, total=False):
    """Serialized repository entry; either ``repo`` or ``url`` is required.

    ``url`` takes precedence when both are present. Backend blocks match the
    inferred or declared VCS. Legacy keys remain available for migration.
    """

    repo: str
    """Repository URL; ``url`` wins when both aliases are supplied."""
    url: str
    """Alternate repository URL, taking precedence over ``repo``."""
    name: str
    """Override the repository name taken from its workspace entry key.

    The name is also the checkout's directory name (``<workspace root>/<name>``),
    so it renames the directory too. ``alias`` adds a handle and changes neither.
    """
    alias: str
    """Extra handle a term matches in addition to the name.

    One case-sensitive string that starts with a letter, digit, or underscore,
    contains only letters, digits, ``_``, ``.``, and ``-``, and is at most 255
    characters. Never changes the checkout directory or the name. An alias equal
    to the entry's own name is ignored.
    """
    groups: list[str]
    """Names of the sets this entry belongs to, selected with ``--group``.

    Each name follows the character rule of ``alias`` and is case-sensitive.
    In a stronger file, leaving the key out keeps the groups of a weaker one, and
    stating it replaces them. A project file only adds.
    """
    path: str
    """Override the default checkout path computed from the workspace and name."""
    workspace_root: str
    """Override the workspace label attached to the resolved entry."""
    vcs: t.Literal["git", "hg", "svn"] | None
    """Declare a backend when the repository URL is ambiguous."""
    working_copy: WorkingCopyConfigDict
    """Target and drift/dirty policy for the main checkout."""
    worktrees: list[WorktreeConfigDict] | None
    """Additional Git checkouts with their own target and sync policy."""
    remotes: dict[str, str | RemoteURLsDict]
    """Named fetch and push URLs, separate from checkout targets."""
    shell_command_after: str | list[str] | None
    """Deprecated: vcspull accepts these commands and never runs them."""
    git: GitOptionsDict
    """Git clone and transport options."""
    hg: HgOptionsDict
    """Mercurial clone and transport options."""
    svn: SvnOptionsDict
    """Subversion checkout and transport options."""
    pin: bool | RepoPinDict
    """Prevent every config rewrite, or only the named operations."""
    pin_reason: str | None
    """Explanation displayed when a pinned entry is skipped."""
    allow_overwrite: bool
    """Set false to protect the entry from import URL replacement."""
    metadata: dict[str, t.Any]
    """JSON-compatible annotations, including import provenance."""
    rev: str | int | None
    """Legacy target; migrate to working_copy.rev."""
    shallow: bool | None
    """Legacy shallow clone request; migrate true to git.depth: 1."""
    depth: int | None
    """Legacy Git history depth; migrate to git.depth."""
    options: RepoOptionsDict
    """Legacy mixed tuning and entry policy; run vcspull migrate."""
    git_options: GitOptionsDict
    """Legacy alias for git; canonical git values take precedence."""
    hg_options: HgOptionsDict
    """Legacy alias for hg; canonical hg values take precedence."""
    svn_options: SvnOptionsDict
    """Legacy alias for svn; canonical svn values take precedence."""


class RawConfigDict(t.TypedDict):
    """Configuration dictionary without any type marshalling or variable resolution.

    Counterpart to :class:`ConfigDict` in the shape a config file supplies:
    paths stay as written and shorthand entries are not yet expanded.

    Attributes
    ----------
    vcs : VCSLiteral
        Version control system backing the repository — ``"git"``, ``"hg"``,
        or ``"svn"``.
    name : str
        Repository name, taken from the key it sits under within its
        workspace root.
    path : StrPath
        Checkout location as written, still a :class:`str` or
        :class:`os.PathLike` carrying any ``~`` or environment variable.
    url : str
        VCS URL in vcspull format, e.g. ``git+git@github.com:user/repo.git``.
    remotes : GitSyncRemoteDict
        Extra git remotes to keep in sync, keyed by remote name.
    """

    vcs: VCSLiteral
    name: str
    path: StrPath
    url: str
    remotes: GitSyncRemoteDict


RawConfigDir = dict[str, RawConfigDict]
RawConfig = dict[str, RawConfigDir]


class _ConfigDictRequired(t.TypedDict):
    """Required fields for resolved vcspull configuration entries."""

    name: str
    path: pathlib.Path
    url: str
    workspace_root: str


class _ConfigDictOptional(_IfDict, total=False):
    """Optional fields for resolved vcspull configuration entries."""

    vcs: VCSLiteral | None
    """The kind the entry states; absent when it is told from the URL."""
    alias: str
    groups: list[str]
    file_if: ConditionsDict
    """Conditions at the top of the entry's file, which hold as well as its own."""
    skip_reason: str
    """Why the entry does not apply here; absent when it does."""
    skipped_file: pathlib.Path
    """File whose conditions skip the entry; absent when its own do."""
    real_paths: list[str]
    """What the checkout and worktree paths resolved to before ``sync`` began."""
    skipped_worktrees: list[pathlib.Path]
    """Worktrees that definitions skipped here name, which prune keeps."""
    other_groups: dict[str, str]
    """Groups the entry has only on other machines, each with the file and reason.

    The reason is empty if a definition with ``if:`` that applies here states
    other groups instead, because that has a notice of its own.
    """
    rev: str | None
    shallow: bool | None
    depth: int | None
    remotes: GitSyncRemoteDict | None
    shell_command_after: str | list[str] | None
    worktrees: list[WorktreeConfigDict] | None
    options: RepoOptionsDict
    working_copy: WorkingCopyConfigDict
    git: GitOptionsDict
    hg: HgOptionsDict
    svn: SvnOptionsDict
    pin: bool | RepoPinDict
    pin_reason: str | None
    allow_overwrite: bool
    metadata: dict[str, t.Any]


class ConfigDict(_ConfigDictRequired, _ConfigDictOptional):
    """Configuration map for vcspull after shorthands and variables resolved."""


ConfigDir = dict[str, ConfigDict]
Config = dict[str, ConfigDir]

WorkspaceRoot = dict[str, ConfigDict | RawConfigDict | str]
WorkspaceRoots = dict[str, WorkspaceRoot]
