"""Configuration scope resolution and project trust.

vcspull reads configuration from four scopes. Weakest first, every scope is
unioned into one stack:

============ =========================================================
Scope        Location
============ =========================================================
``system``   ``/etc/vcspull/*.{yaml,yml,json}``
``user``     the user config directory, then ``~/.vcspull.{yaml,json}``
``project``  ``.vcspull.{yaml,yml,json}`` in each ancestor of the
             working directory, outermost first
============ =========================================================

Everything here is a resolver: it decides *which* files participate and
*whether* a project file may act, never what a file means. Nothing in this
module parses repository entries, and nothing prompts — a caller that needs
consent gets the list of offending destinations from :func:`requires_trust`
and decides how to ask.
"""

from __future__ import annotations

import os
import pathlib
import typing as t

from ..util import expand_home, get_config_dir, resolve_home, user_config_dirs

if t.TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

ConfigScope = t.Literal["system", "user", "project", "external"]
"""Where a configuration file lives, and therefore how much it is trusted."""

CONFIG_SUFFIXES: t.Final = (".yaml", ".yml", ".json")
"""Recognized config suffixes, weakest first within a single directory."""

SYSTEM_CONFIG_DIR: t.Final = pathlib.Path("/etc/vcspull")
"""Machine-wide configuration directory."""

PROJECT_CONFIG_STEM: t.Final = ".vcspull"
"""Basename of a project configuration, before its suffix."""

_PROJECT_FILENAMES: t.Final = frozenset(
    f"{PROJECT_CONFIG_STEM}{suffix}" for suffix in CONFIG_SUFFIXES
)
_HOME_DOTFILE_NAMES: t.Final = (".vcspull.yaml", ".vcspull.json")

_TRUTHY: t.Final = frozenset({"1", "true", "yes", "on"})


def _real(path: pathlib.Path) -> pathlib.Path:
    """Return *path* with ``~`` expanded and every symlink followed.

    Both sides of a containment or ceiling comparison go through this, so a
    symlinked ``$HOME`` stops the project walk and a symlinked workspace root
    cannot smuggle a destination back out of its directory.

    Examples
    --------
    >>> link = tmp_path / "link"
    >>> link.symlink_to(tmp_path, target_is_directory=True)
    >>> _real(link / "sub") == _real(tmp_path / "sub")
    True
    """
    return pathlib.Path(os.path.realpath(path.expanduser()))


class ConfigSource(t.NamedTuple):
    """One configuration file in the resolution stack.

    Sources are ordered weakest to strongest, so a later source overrides an
    earlier one for any repository they both name.
    """

    scope: ConfigScope
    """Scope this file was resolved from."""

    path: pathlib.Path
    """Absolute path to the configuration file."""

    trust_root: pathlib.Path
    """Directory whose trust governs this file. Its own directory, for a
    project config; the containing scope directory otherwise."""

    @property
    def gated(self) -> bool:
        """Return ``True`` when this source needs a containment check.

        Examples
        --------
        >>> project = ConfigSource(
        ...     "project", pathlib.Path("/w/.vcspull.yaml"), pathlib.Path("/w")
        ... )
        >>> project.gated
        True
        >>> ConfigSource(
        ...     "user", pathlib.Path("/h/.vcspull.yaml"), pathlib.Path("/h")
        ... ).gated
        False
        """
        return self.scope == "project"


def env_flag(name: str, environ: Mapping[str, str] = os.environ) -> bool:
    """Return whether an environment variable is set to a truthy word.

    Parameters
    ----------
    name : str
        Environment variable to read.
    environ : Mapping[str, str]
        Environment to read from. Defaults to :data:`os.environ`.

    Examples
    --------
    >>> env_flag("VCSPULL_YES", {"VCSPULL_YES": "1"})
    True
    >>> env_flag("VCSPULL_YES", {"VCSPULL_YES": "0"})
    False
    >>> env_flag("VCSPULL_YES", {})
    False
    """
    return environ.get(name, "").strip().lower() in _TRUTHY


def ceiling_paths(
    environ: Mapping[str, str] = os.environ,
    *,
    home: pathlib.Path,
) -> frozenset[pathlib.Path]:
    """Return the directories the upward walk stops at.

    ``VCSPULL_CEILING_PATHS`` replaces the default stop set. Setting it to an
    empty value lets the walk run to the filesystem root. Every entry is
    resolved, so a ceiling reached through a symlink still stops the walk.

    Parameters
    ----------
    environ : Mapping[str, str]
        Environment to read from. Defaults to :data:`os.environ`.
    home : pathlib.Path
        User home directory, the default ceiling.

    Examples
    --------
    >>> ceiling_paths({}, home=tmp_path) == frozenset({_real(tmp_path)})
    True
    >>> sorted(
    ...     ceiling_paths(
    ...         {"VCSPULL_CEILING_PATHS": f"/srv{os.pathsep}/opt"},
    ...         home=tmp_path,
    ...     )
    ... )
    [PosixPath('/opt'), PosixPath('/srv')]
    >>> ceiling_paths({"VCSPULL_CEILING_PATHS": ""}, home=tmp_path)
    frozenset()
    """
    raw = environ.get("VCSPULL_CEILING_PATHS")
    if raw is None:
        return frozenset({_real(home)})
    return frozenset(
        _real(pathlib.Path(entry)) for entry in raw.split(os.pathsep) if entry
    )


def project_dirs(
    cwd: pathlib.Path,
    *,
    ceilings: frozenset[pathlib.Path],
) -> tuple[pathlib.Path, ...]:
    """Return the ancestors of *cwd* that may hold a project config.

    Outermost first, so the returned order is weakest to strongest. A ceiling
    directory stops the walk and is itself excluded; the filesystem root ends
    it either way.

    Parameters
    ----------
    cwd : pathlib.Path
        Directory to walk up from.
    ceilings : frozenset of pathlib.Path
        Resolved directories to stop at, from :func:`ceiling_paths`.

    Examples
    --------
    >>> home = pathlib.Path("/home/u")
    >>> project_dirs(pathlib.Path("/home/u/work/api"), ceilings=frozenset({home}))
    (PosixPath('/home/u/work'), PosixPath('/home/u/work/api'))

    Standing on the ceiling yields nothing:

    >>> project_dirs(home, ceilings=frozenset({home}))
    ()

    Outside the ceiling, the walk runs to the root:

    >>> project_dirs(pathlib.Path("/srv/app"), ceilings=frozenset({home}))
    (PosixPath('/'), PosixPath('/srv'), PosixPath('/srv/app'))
    """
    walked: list[pathlib.Path] = []
    for directory in (cwd, *cwd.parents):
        if _real(directory) in ceilings:
            break
        walked.append(directory)
    walked.reverse()
    return tuple(walked)


def _config_files_in(directory: pathlib.Path) -> tuple[pathlib.Path, ...]:
    """Return sorted config files directly inside *directory*.

    A directory that cannot be listed, or one holding a *directory* named
    ``foo.yaml``, contributes nothing rather than raising.

    Examples
    --------
    >>> scope_dir = tmp_path / "scope"
    >>> (scope_dir / "not-a-file.yaml").mkdir(parents=True)
    >>> _ = (scope_dir / "b.json").write_text("{}", encoding="utf-8")
    >>> _ = (scope_dir / "a.yaml").write_text("", encoding="utf-8")
    >>> [path.name for path in _config_files_in(scope_dir)]
    ['a.yaml', 'b.json']
    >>> _config_files_in(tmp_path / "missing")
    ()
    """
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return ()
    return tuple(
        entry
        for entry in entries
        if entry.suffix in CONFIG_SUFFIXES and entry.is_file()
    )


def _project_files_in(directory: pathlib.Path) -> tuple[pathlib.Path, ...]:
    """Return the project configs directly inside *directory*.

    Examples
    --------
    >>> _ = (tmp_path / ".vcspull.yaml").write_text("", encoding="utf-8")
    >>> _ = (tmp_path / ".vcspull.json").write_text("{}", encoding="utf-8")
    >>> [path.name for path in _project_files_in(tmp_path)]
    ['.vcspull.yaml', '.vcspull.json']
    """
    found: list[pathlib.Path] = []
    for suffix in CONFIG_SUFFIXES:
        candidate = directory / f"{PROJECT_CONFIG_STEM}{suffix}"
        if candidate.is_file():
            found.append(candidate)
    return tuple(found)


def resolve_sources(
    *,
    cwd: pathlib.Path,
    home: pathlib.Path | None = None,
    environ: Mapping[str, str] = os.environ,
    include_project: bool = True,
) -> tuple[ConfigSource, ...]:
    """Return the configuration stack in effect, weakest source first.

    Parameters
    ----------
    cwd : pathlib.Path
        Working directory the project walk starts from.
    home : pathlib.Path, optional
        User home directory, the default project-walk ceiling. Defaults to
        :meth:`pathlib.Path.home`.
    environ : Mapping[str, str]
        Environment to read from. Defaults to :data:`os.environ`.
    include_project : bool
        Set ``False`` (or export ``VCSPULL_NO_PROJECT=1``) to drop the project
        scope and resolve only system and user configuration.

    Returns
    -------
    tuple of ConfigSource
        Existing files only, ordered weakest to strongest, deduplicated by
        resolved target path so symlinked user dotfiles are never re-added as
        project configurations.

    Raises
    ------
    vcspull.exc.MultipleConfigError
        When both ``~/.vcspull.yaml`` and ``~/.vcspull.json`` exist.

    Examples
    --------
    A project config in the working directory joins the stack:

    >>> _ = (tmp_path / ".vcspull.yaml").write_text("", encoding="utf-8")
    >>> [source.scope for source in resolve_sources(cwd=tmp_path, home=tmp_path.parent)]
    ['project']

    ``VCSPULL_NO_PROJECT`` drops it:

    >>> resolve_sources(
    ...     cwd=tmp_path,
    ...     home=tmp_path.parent,
    ...     environ={"VCSPULL_NO_PROJECT": "1"},
    ... )
    ()
    """
    from ..config import find_home_config_files

    resolved_home = resolve_home(home, environ)
    sources: list[ConfigSource] = []
    seen: set[pathlib.Path] = set()

    def _append_source(
        scope: ConfigScope,
        path: pathlib.Path,
        trust_root: pathlib.Path,
    ) -> None:
        real_path = _real(path)
        if real_path in seen:
            return
        seen.add(real_path)
        sources.append(ConfigSource(scope, path, trust_root))

    for path in _config_files_in(SYSTEM_CONFIG_DIR):
        _append_source("system", path, SYSTEM_CONFIG_DIR)

    user_dir = get_config_dir(home=resolved_home, environ=environ)
    for path in _config_files_in(user_dir):
        _append_source("user", path, user_dir)

    # Delegated rather than reimplemented so that owning two home dotfiles
    # still raises MultipleConfigError, as it did before scopes existed.
    for path in find_home_config_files(home=resolved_home):
        _append_source("user", path, path.parent)

    if include_project and not env_flag("VCSPULL_NO_PROJECT", environ):
        ceilings = ceiling_paths(environ, home=resolved_home)
        for directory in project_dirs(cwd, ceilings=ceilings):
            for path in _project_files_in(directory):
                _append_source("project", path, directory)

    return tuple(sources)


def _lexical_norm(path: pathlib.Path) -> pathlib.Path:
    """Collapse ``.`` and ``..`` segments in *path* without following symlinks."""
    base = path if path.is_absolute() else pathlib.Path.cwd() / path
    stack: list[str] = []
    for part in base.parts[1:]:
        if part in {"", "."}:
            continue
        if part == "..":
            if stack:
                stack.pop()
        else:
            stack.append(part)
    return pathlib.Path(base.anchor, *stack)


def _follow_hops(
    path: pathlib.Path,
    *,
    raw_home: pathlib.Path,
    real_home: pathlib.Path,
) -> tuple[pathlib.Path, ...]:
    """Return lexical, intermediate symlink, and resolved paths for *path*."""
    hops: list[pathlib.Path] = []
    visited: set[pathlib.Path] = set()
    cur = _lexical_norm(path)

    for _ in range(40):
        if cur in visited:
            break
        visited.add(cur)
        hops.append(cur)
        if raw_home != real_home and _is_within(cur, raw_home):
            hops.append(real_home / cur.relative_to(raw_home))
        if not cur.is_symlink():
            break
        try:
            target = cur.readlink()
        except OSError:
            break
        cur = _lexical_norm(target if target.is_absolute() else cur.parent / target)

    hops.append(_real(path))
    return tuple(dict.fromkeys(hops))


def classify_scope(
    config_path: pathlib.Path,
    *,
    cwd: pathlib.Path,
    home: pathlib.Path,
    environ: Mapping[str, str] = os.environ,
) -> ConfigScope:
    """Return the scope a single configuration file belongs to.

    Unlike :func:`resolve_sources`, this answers the question for a path the
    caller already holds — a ``--file`` argument, or the file a write command
    is about to touch. A path that is neither user, system, nor inside an
    active project directory is ``external``.

    Parameters
    ----------
    config_path : pathlib.Path
        Configuration file to classify.
    cwd : pathlib.Path
        Working directory.
    home : pathlib.Path
        User home directory.
    environ : Mapping[str, str]
        Environment to read from. Defaults to :data:`os.environ`.

    Examples
    --------
    >>> project = tmp_path / "proj"
    >>> project.mkdir()
    >>> classify_scope(
    ...     project / ".vcspull.yaml", cwd=project, home=tmp_path / "home"
    ... )
    'project'
    >>> classify_scope(
    ...     tmp_path / "home" / ".vcspull.yaml",
    ...     cwd=project,
    ...     home=tmp_path / "home",
    ... )
    'user'
    >>> classify_scope(
    ...     tmp_path / "elsewhere.yaml", cwd=project, home=tmp_path / "home"
    ... )
    'external'
    """
    raw_home = _lexical_norm(resolve_home(home, environ))
    real_home = _real(raw_home)
    lexical_cwd = _lexical_norm(expand_home(cwd, raw_home))
    expanded = expand_home(config_path, raw_home)
    if not expanded.is_absolute():
        expanded = lexical_cwd / expanded

    lexical = _lexical_norm(expanded)
    candidates: tuple[pathlib.Path, ...] = (
        (lexical, real_home / lexical.relative_to(raw_home))
        if raw_home != real_home and _is_within(lexical, raw_home)
        else (lexical,)
    )

    if any(
        cand.parent in {raw_home, real_home} and cand.name in _PROJECT_FILENAMES
        for cand in candidates
    ):
        return "user"

    for user_base in user_config_dirs(home=raw_home, environ=environ):
        for hop in _follow_hops(user_base, raw_home=raw_home, real_home=real_home):
            if any(_is_within(cand, hop) for cand in candidates):
                return "user"

    for dotfile_name in _HOME_DOTFILE_NAMES:
        dotfile = raw_home / dotfile_name
        if dotfile.is_file():
            hops = _follow_hops(dotfile, raw_home=raw_home, real_home=real_home)
            if any(cand in hops for cand in candidates):
                return "user"

    active_user_dir = get_config_dir(home=raw_home, environ=environ)
    for user_file in _config_files_in(active_user_dir):
        hops = _follow_hops(user_file, raw_home=raw_home, real_home=real_home)
        if any(cand in hops for cand in candidates):
            return "user"

    xdg_config_dirs = environ.get("XDG_CONFIG_DIRS", "").strip()
    system_bases = [SYSTEM_CONFIG_DIR]
    if xdg_config_dirs:
        system_bases.extend(
            expand_home(pathlib.Path(entry.strip()), raw_home) / "vcspull"
            for entry in xdg_config_dirs.split(os.pathsep)
            if entry.strip()
        )
    else:
        system_bases.append(pathlib.Path("/etc/xdg/vcspull"))
    for base in system_bases:
        for hop in _follow_hops(base, raw_home=raw_home, real_home=real_home):
            if any(_is_within(cand, hop) for cand in candidates):
                return "system"
        for sys_file in _config_files_in(base):
            hops = _follow_hops(sys_file, raw_home=raw_home, real_home=real_home)
            if any(cand in hops for cand in candidates):
                return "system"

    real_cwd = _real(lexical_cwd)
    entry_dir = _real(expanded.parent)
    ceilings = ceiling_paths(environ, home=real_home)
    active_project_dirs = {
        _real(directory) for directory in project_dirs(lexical_cwd, ceilings=ceilings)
    }
    is_ancestor_project_config = (
        expanded.name in _PROJECT_FILENAMES and entry_dir in active_project_dirs
    )
    return (
        "project"
        if is_ancestor_project_config
        or _is_within(entry_dir, real_cwd)
        or _is_within(lexical.parent, lexical_cwd)
        else "external"
    )


def _is_within(path: pathlib.Path, directory: pathlib.Path) -> bool:
    """Return whether *path* is *directory* or lives beneath it.

    Examples
    --------
    >>> _is_within(pathlib.Path("/w/vendor/x"), pathlib.Path("/w"))
    True
    >>> _is_within(pathlib.Path("/w"), pathlib.Path("/w"))
    True
    >>> _is_within(pathlib.Path("/workspace"), pathlib.Path("/w"))
    False
    """
    return path == directory or directory in path.parents


def escaping_destinations(
    destinations: Iterable[pathlib.Path],
    *,
    config_dir: pathlib.Path,
    cwd: pathlib.Path,
) -> tuple[pathlib.Path, ...]:
    """Return the repository destinations that resolve outside *config_dir*.

    A configuration is *contained* when every repository it declares would be
    checked out at or beneath the directory holding it. Containment is what
    keeps the trust gate quiet for the overwhelming majority of project
    configs, which target ``./vendor`` or a sibling checkout.

    The check is over destinations rather than the workspace-root keys, because
    a repository entry may override its destination with ``path:`` and never
    consult its workspace root at all. Symlinks are followed on both sides, so
    a destination that points out of the tree through a link is still reported.

    Parameters
    ----------
    destinations : Iterable[pathlib.Path]
        Checkout destinations, as :func:`vcspull.config.extract_repos` computes
        them.
    config_dir : pathlib.Path
        Directory holding the configuration file.
    cwd : pathlib.Path
        Working directory, used to resolve relative destinations.

    Returns
    -------
    tuple of pathlib.Path
        Offending destinations, resolved, in order and without duplicates.
        Empty when the configuration is contained.

    Examples
    --------
    >>> project = tmp_path / "project"
    >>> project.mkdir()
    >>> escaping_destinations(
    ...     [project / "vendor" / "flask"], config_dir=project, cwd=project
    ... )
    ()
    >>> escaping_destinations(
    ...     [pathlib.Path("~/.ssh/evil")], config_dir=project, cwd=project
    ... ) == (_real(pathlib.Path("~/.ssh/evil")),)
    True
    """
    root = _real(config_dir)
    escaping: list[pathlib.Path] = []

    for destination in destinations:
        target = pathlib.Path(os.path.expandvars(str(destination)))
        if not target.expanduser().is_absolute():
            target = cwd / target
        resolved = _real(target)
        if not _is_within(resolved, root):
            escaping.append(resolved)

    return tuple(dict.fromkeys(escaping))


def requires_trust(
    source: ConfigSource,
    destinations: Iterable[pathlib.Path],
    *,
    cwd: pathlib.Path,
    trusted: frozenset[pathlib.Path],
) -> tuple[pathlib.Path, ...]:
    """Return the destinations that need explicit consent before loading.

    Empty means the source may load silently: system, user, and explicit
    configurations are automatic, an already-trusted project directory is
    remembered, and a contained project config never asks.

    Parameters
    ----------
    source : ConfigSource
        Source under consideration.
    destinations : Iterable[pathlib.Path]
        Checkout destinations that file declares.
    cwd : pathlib.Path
        Working directory, used to resolve relative destinations.
    trusted : frozenset of pathlib.Path
        Resolved directories from :func:`read_trusted`.

    Examples
    --------
    >>> project = tmp_path / "project"
    >>> project.mkdir()
    >>> source = ConfigSource("project", project / ".vcspull.yaml", project)
    >>> escaping = [pathlib.Path("~/.ssh/evil")]
    >>> requires_trust(
    ...     source, escaping, cwd=project, trusted=frozenset()
    ... ) == (_real(pathlib.Path("~/.ssh/evil")),)
    True

    A user-scope source is never gated, and neither is a trusted directory:

    >>> user = ConfigSource("user", tmp_path / "u.yaml", tmp_path)
    >>> requires_trust(user, escaping, cwd=project, trusted=frozenset())
    ()
    >>> requires_trust(
    ...     source, escaping, cwd=project, trusted=frozenset({_real(project)})
    ... )
    ()
    """
    if not source.gated:
        return ()
    if _real(source.trust_root) in trusted:
        return ()
    return escaping_destinations(
        destinations,
        config_dir=source.trust_root,
        cwd=cwd,
    )


def trust_state_file(
    *,
    home: pathlib.Path | None = None,
    environ: Mapping[str, str] = os.environ,
) -> pathlib.Path:
    """Return the file recording trusted project directories.

    Parameters
    ----------
    home : pathlib.Path, optional
        User home directory. Defaults to :meth:`pathlib.Path.home`.
    environ : Mapping[str, str]
        Environment to read from. Defaults to :data:`os.environ`.

    Examples
    --------
    >>> trust_state_file(
    ...     home=pathlib.Path("/home/u"), environ={"XDG_STATE_HOME": "/state"}
    ... )
    PosixPath('/state/vcspull/trusted')
    >>> trust_state_file(home=pathlib.Path("/home/u"), environ={})
    PosixPath('/home/u/.local/state/vcspull/trusted')
    """
    home = (home or pathlib.Path.home()).expanduser()
    state_home = environ.get("XDG_STATE_HOME")
    base = (
        pathlib.Path(state_home).expanduser()
        if state_home
        else home / ".local" / "state"
    )
    return base / "vcspull" / "trusted"


def read_trusted(state_file: pathlib.Path) -> frozenset[pathlib.Path]:
    """Return the trusted project directories recorded in *state_file*.

    A missing or unreadable state file means nothing is trusted yet.

    Examples
    --------
    >>> read_trusted(tmp_path / "never-written")
    frozenset()
    >>> state = tmp_path / "trusted"
    >>> write_trusted(state, [pathlib.Path("/w/api")])
    >>> read_trusted(state)
    frozenset({PosixPath('/w/api')})
    """
    try:
        content = state_file.read_text(encoding="utf-8")
    except OSError:
        return frozenset()
    return frozenset(
        pathlib.Path(line.strip()) for line in content.splitlines() if line.strip()
    )


def write_trusted(
    state_file: pathlib.Path,
    directories: Iterable[pathlib.Path],
) -> None:
    """Record *directories* as the complete set of trusted project directories.

    Examples
    --------
    >>> state = tmp_path / "state" / "trusted"
    >>> write_trusted(state, [pathlib.Path("/w/b"), pathlib.Path("/w/a")])
    >>> state.read_text(encoding="utf-8").splitlines()
    ['/w/a', '/w/b']
    """
    state_file.parent.mkdir(parents=True, exist_ok=True)
    lines = sorted(str(directory) for directory in directories)
    state_file.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")


def trust_directory(state_file: pathlib.Path, directory: pathlib.Path) -> None:
    """Add *directory* to the trusted set.

    The project directory is recorded rather than the file, so a second config
    in an already-trusted project does not ask again.

    Examples
    --------
    >>> state = tmp_path / "trusted"
    >>> trust_directory(state, tmp_path / "api")
    >>> _real(tmp_path / "api") in read_trusted(state)
    True
    """
    write_trusted(state_file, read_trusted(state_file) | {_real(directory)})


def untrust_directory(state_file: pathlib.Path, directory: pathlib.Path) -> None:
    """Remove *directory* from the trusted set.

    Examples
    --------
    >>> state = tmp_path / "trusted"
    >>> trust_directory(state, tmp_path / "api")
    >>> untrust_directory(state, tmp_path / "api")
    >>> read_trusted(state)
    frozenset()
    """
    write_trusted(state_file, read_trusted(state_file) - {_real(directory)})
