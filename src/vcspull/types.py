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

import pathlib
import typing as t
from typing import TypeAlias, TypedDict

if t.TYPE_CHECKING:
    from libvcs._internal.types import StrPath, VCSLiteral
    from libvcs.cmd.git_filter import GitFilter
    from libvcs.sync.git import GitSyncRemoteDict


class _WorktreeConfigDictRequired(TypedDict):
    """Configuration for a single git worktree.

    Worktrees allow checking out multiple branches/tags/commits of a repository
    simultaneously in separate directories.

    Exactly one of ``tag``, ``branch``, or ``commit`` must be specified.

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


class _WorktreeConfigDictOptional(TypedDict, total=False):
    """Optional configuration for a single git worktree."""

    tag: str | None
    """Tag to checkout (creates detached HEAD)."""

    branch: str | None
    """Branch to checkout (can be updated/pulled)."""

    commit: str | None
    """Commit SHA to checkout (creates detached HEAD)."""

    detach: bool | None
    """Force detached HEAD. Default: True for tag/commit, False for branch."""

    lock: bool | None
    """Lock the worktree to prevent accidental removal."""

    lock_reason: str | None
    """Reason for locking. If provided, implies lock=True."""


class WorktreeConfigDict(
    _WorktreeConfigDictRequired,
    _WorktreeConfigDictOptional,
):
    """Configuration for a single git worktree."""


RepoPinDict = TypedDict(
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

    options:
      pin:
        import: true

Pin import and fmt::

    options:
      pin:
        import: true
        fmt: true
"""


class GitFilterBlobNoneDict(TypedDict):
    """``{kind: blob:none}``: omit all file contents."""

    kind: t.Literal["blob:none"]


class GitFilterBlobLimitDict(TypedDict):
    """``{kind: blob:limit, size: ...}``: omit files of ``size`` or larger."""

    kind: t.Literal["blob:limit"]

    size: int | str
    """Byte count, or a count with a ``k``/``m``/``g`` suffix such as ``"1m"``."""


class GitFilterTreeDict(TypedDict):
    """``{kind: tree, depth: ...}``: omit trees and files ``depth`` or deeper."""

    kind: t.Literal["tree"]

    depth: int
    """Tree depth, ``0`` or more."""


class GitFilterObjectTypeDict(TypedDict):
    """``{kind: object:type, object_type: ...}``: keep one object type."""

    kind: t.Literal["object:type"]

    object_type: t.Literal["tag", "commit", "tree", "blob"]
    """Object type to keep."""


class GitFilterSparseOidDict(TypedDict):
    """``{kind: sparse:oid, oid: ...}``: keep files a sparse-checkout spec keeps."""

    kind: t.Literal["sparse:oid"]

    oid: str
    """Blob holding the sparse-checkout spec, such as ``HEAD:.sparse``."""


class GitFilterAutoDict(TypedDict):
    """``{kind: auto}``: use the filter the server suggests (git 2.54+)."""

    kind: t.Literal["auto"]


class GitFilterCombineDict(TypedDict):
    """``{kind: combine, filters: [...]}``: apply every listed filter."""

    kind: t.Literal["combine"]

    filters: list[GitFilterEntry]
    """One or more filters."""


GitFilterMappingDict: TypeAlias = (
    GitFilterBlobNoneDict
    | GitFilterBlobLimitDict
    | GitFilterTreeDict
    | GitFilterObjectTypeDict
    | GitFilterSparseOidDict
    | GitFilterAutoDict
    | GitFilterCombineDict
)
"""A partial-clone filter written as a mapping, tagged by ``kind``."""


class _GitFilterSchemaHint:
    """JSON Schema hint for a filter spec string, read by the schema generator.

    pydantic looks these two methods up by name, so vcspull never imports
    pydantic; outside ``scripts/generate_schema.py`` the hint is inert.
    Validation goes through libvcs's ``parse_filter``, the same parser config
    loading uses.
    """

    #: Shown to editors. ``parse_filter`` stays the authority on validity.
    pattern: t.ClassVar[str] = (
        r"^(blob:none|blob:limit=\d+[kKmMgG]?|tree:\d+|"
        r"object:type=(tag|commit|tree|blob)|sparse:oid=.+|auto|combine:.+)$"
    )

    @staticmethod
    def _check(value: str) -> str:
        from libvcs.cmd.git_filter import parse_filter

        parse_filter(value)
        return value

    def __get_pydantic_core_schema__(self, source: t.Any, handler: t.Any) -> t.Any:
        """Return a pydantic-core schema: a ``str`` checked by ``parse_filter``."""
        return {
            "type": "function-after",
            "function": {"type": "no-info", "function": self._check},
            "schema": {"type": "str"},
        }

    def __get_pydantic_json_schema__(
        self,
        core_schema: t.Any,
        handler: t.Any,
    ) -> dict[str, t.Any]:
        """Return the JSON Schema for the string form of a filter.

        ``type: string`` matters: ``enum`` and ``pattern`` alone would let a
        mapping through this branch of the filter's ``anyOf``.
        """
        return {
            "type": "string",
            "anyOf": [
                {"enum": ["blob:none", "tree:0", "auto"]},
                {"pattern": self.pattern},
            ],
            "description": (
                "Git partial-clone filter spec, e.g. 'blob:none', 'tree:0', "
                "'blob:limit=1m', or 'combine:blob:none+tree:3'."
            ),
        }


GitFilterSpecStr = t.Annotated[str, _GitFilterSchemaHint()]
"""A filter spec string; a plain ``str`` at runtime and to type checkers."""

GitFilterEntry: TypeAlias = GitFilterSpecStr | GitFilterMappingDict
"""One filter: a git spec string such as ``"blob:none"``, or a mapping."""

GitFilterValue: TypeAlias = GitFilterEntry | list[GitFilterEntry]
"""``git_options.filter``: one filter, or a list of filters to apply together."""


class GitOptionsDict(TypedDict, total=False):
    """Git-only clone settings, stored under a repo entry's ``git_options:`` key.

    Examples
    --------
    Keep full history but fetch file contents only for the checkout::

        git_options:
          filter: blob:none

    Clone 50 commits of history, leaving out files of 1 MiB or more::

        git_options:
          depth: 50
          filter:
            kind: blob:limit
            size: 1m
    """

    shallow: bool
    """If ``True``, clone with ``--depth 1``. ``depth`` wins when both are set."""

    depth: int
    """Clone with history truncated to ``depth`` commits."""

    filter: GitFilterValue
    """Partial-clone filter for ``git clone --filter``, e.g. ``blob:none``.

    A list applies every filter in it.
    """


class RepoOptionsDict(TypedDict, total=False):
    """Per-repository options stored under the ``options:`` key in a repo entry.

    Two groups of keys live here:

    - **Sync tuning** (``rev``) — forwarded to libvcs to choose what to check
      out. ``shallow``/``depth`` are still read here but deprecated in favor of
      :class:`GitOptionsDict`.
    - **Mutation policy** (``pin``, ``allow_overwrite``, ``pin_reason``) — guards
      whether vcspull's commands may rewrite this config entry.

    Note: ``pin`` here controls vcspull config mutation. It is distinct from
    ``WorktreeConfigDict.lock`` which prevents git worktree removal.

    Examples
    --------
    Pin to a ref::

        options:
          rev: v1.2.3

    Pin all operations::

        options:
          pin: true
          pin_reason: "pinned to upstream"

    Pin only import (prevent ``--sync`` from replacing URL)::

        options:
          pin:
            import: true

    Shorthand form — equivalent to ``pin: {import: true}``::

        options:
          allow_overwrite: false
    """

    rev: str
    """Commit, tag, or branch to check out on sync (libvcs ``rev``).

    Distinct from ``pin``, which guards config mutation rather than pinning a
    git ref.
    """

    shallow: bool
    """Deprecated: use ``git_options.shallow``; still read, with a warning.

    Run ``vcspull migrate`` to move it.
    """

    depth: int
    """Deprecated: use ``git_options.depth``; still read, with a warning.

    Run ``vcspull migrate`` to move it.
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


class _RepoEntryDictRequired(TypedDict):
    """Raw per-repository entry as written to .vcspull.yaml.

    Examples
    --------
    Minimal entry::

        repo: git+git@github.com:user/myrepo.git

    Pinned to a ref and shallow-cloned::

        repo: git+git@github.com:user/myrepo.git
        options:
          rev: v1.2.3
        git_options:
          depth: 50

    With pin options::

        repo: git+git@github.com:user/myrepo.git
        options:
          pin:
            import: true
          pin_reason: "pinned to company fork"
    """

    repo: str
    """VCS URL in vcspull format, e.g. ``git+git@github.com:user/repo.git``."""


class _RepoEntryDictOptional(TypedDict, total=False):
    """Optional raw per-repository entry fields."""

    rev: str
    """Deprecated top-level form of ``options.rev``; still read, with a warning.

    Run ``vcspull migrate`` to relocate it under ``options:``.
    """

    shallow: bool
    """Deprecated top-level form of ``git_options.shallow``; still read, with a
    warning.

    Run ``vcspull migrate`` to relocate it under ``git_options:``.
    """

    options: RepoOptionsDict
    """Sync tuning (``rev``) plus mutation policy."""

    git_options: GitOptionsDict
    """Git-only clone settings: ``shallow``, ``depth``, and ``filter``."""


class RepoEntryDict(_RepoEntryDictRequired, _RepoEntryDictOptional):
    """Raw per-repository entry as written to .vcspull.yaml."""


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


class _ConfigDictRequired(TypedDict):
    """Required fields for resolved vcspull configuration entries."""

    vcs: VCSLiteral | None
    name: str
    path: pathlib.Path
    url: str
    workspace_root: str


class _ConfigDictOptional(TypedDict, total=False):
    """Optional fields for resolved vcspull configuration entries."""

    rev: str | None
    shallow: bool | None
    depth: int | None
    filter: GitFilter | list[GitFilter] | None
    remotes: GitSyncRemoteDict | None
    shell_command_after: list[str] | None
    worktrees: list[WorktreeConfigDict] | None
    options: RepoOptionsDict
    git_options: GitOptionsDict


class ConfigDict(_ConfigDictRequired, _ConfigDictOptional):
    """Configuration map for vcspull after shorthands and variables resolved."""


ConfigDir = dict[str, ConfigDict]
Config = dict[str, ConfigDir]

# ---------------------------------------------------------------------------
# Workspace root aliases
# ---------------------------------------------------------------------------

WorkspaceRoot = ConfigDir

WorkspaceRoots: TypeAlias = dict[pathlib.Path, WorkspaceRoot]
