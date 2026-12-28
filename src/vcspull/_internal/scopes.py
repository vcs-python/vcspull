"""Configuration scope resolution and structural project containment.

vcspull reads configuration from three scopes. Weakest first, every scope is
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
*whether* a project file's destinations stay inside its directory, never what a
file means.
"""

from __future__ import annotations

import os
import pathlib
import typing as t

if t.TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

ConfigScope = t.Literal["system", "user", "project", "external"]
"""Where a configuration file lives in the scope stack."""

CONFIG_SUFFIXES: t.Final = (".yaml", ".yml", ".json")
"""Recognized config suffixes, weakest first within a single directory."""

SYSTEM_CONFIG_DIR: t.Final = pathlib.Path("/etc/vcspull")
"""Machine-wide configuration directory."""

PROJECT_CONFIG_STEM: t.Final = ".vcspull"
"""Basename of a project configuration, before its suffix."""

PROJECT_FILENAMES: t.Final = tuple(
    f"{PROJECT_CONFIG_STEM}{suffix}" for suffix in CONFIG_SUFFIXES
)

_TRUTHY: t.Final = frozenset({"1", "true", "yes", "on"})


def _expand_home(path: pathlib.Path, home: pathlib.Path) -> pathlib.Path:
    """Expand leading ``~`` in *path* against *home*, safely handling ``~user``.

    Examples
    --------
    >>> _expand_home(pathlib.Path("~/.vcspull.yaml"), pathlib.Path("/home/u"))
    PosixPath('/home/u/.vcspull.yaml')
    >>> _expand_home(pathlib.Path("~"), pathlib.Path("/home/u"))
    PosixPath('/home/u')
    >>> _expand_home(pathlib.Path("/etc/vcspull"), pathlib.Path("/home/u"))
    PosixPath('/etc/vcspull')
    """
    raw = str(path)
    if raw == "~":
        return home
    for sep in (os.sep, *([os.altsep] if os.altsep else [])):
        prefix = f"~{sep}"
        if raw.startswith(prefix):
            return home / raw[len(prefix) :]
    if raw.startswith("~"):
        try:
            return path.expanduser()
        except RuntimeError:
            return path
    return path


def _resolve_home(
    home: pathlib.Path | None = None,
    environ: Mapping[str, str] = os.environ,
) -> pathlib.Path:
    """Resolve an absolute user home directory from *home* or *environ*.

    Examples
    --------
    >>> _resolve_home(None, {"HOME": "/tmp/custom-home"})
    PosixPath('/tmp/custom-home')
    >>> _resolve_home(pathlib.Path("~/sub"), {"HOME": "/tmp/custom-home"})
    PosixPath('/tmp/custom-home/sub')
    """
    env_home: pathlib.Path | None = None
    for key in ("HOME", "USERPROFILE"):
        raw_env = environ.get(key, "").strip()
        if raw_env:
            cand = pathlib.Path(raw_env)
            if cand.is_absolute():
                env_home = cand
                break
    if env_home is None:
        try:
            import pwd  # absent on Windows

            env_home = pathlib.Path(pwd.getpwuid(os.getuid()).pw_dir)
        except (AttributeError, ImportError, KeyError, OSError):
            env_home = pathlib.Path("/nonexistent-home")

    if home is None:
        return env_home
    expanded = _expand_home(home, env_home)
    return expanded if expanded.is_absolute() else env_home / expanded


def _user_config_dirs(
    *,
    home: pathlib.Path,
    environ: Mapping[str, str] = os.environ,
) -> tuple[pathlib.Path, ...]:
    """Return candidate user configuration directories in precedence order.

    Relative paths in ``VCSPULL_CONFIGDIR`` and ``XDG_CONFIG_HOME`` are ignored
    in accordance with the XDG Base Directory Specification so repo-local
    directories are never promoted to ``user`` scope.

    Examples
    --------
    >>> _user_config_dirs(
    ...     home=pathlib.Path("/home/u"),
    ...     environ={"VCSPULL_CONFIGDIR": "", "XDG_CONFIG_HOME": "relative"},
    ... )
    (PosixPath('/home/u/.config/vcspull'), PosixPath('/home/u/.vcspull'))
    """
    dirs: list[pathlib.Path] = []
    custom = environ.get("VCSPULL_CONFIGDIR", "").strip()
    if custom:
        custom_path = _expand_home(pathlib.Path(custom), home)
        if custom_path.is_absolute():
            dirs.append(custom_path)

    xdg_raw = environ.get("XDG_CONFIG_HOME", "").strip()
    xdg_path = _expand_home(pathlib.Path(xdg_raw), home) if xdg_raw else None
    if xdg_path is not None and xdg_path.is_absolute():
        dirs.append(xdg_path / "vcspull")
    else:
        dirs.append(home / ".config" / "vcspull")

    dirs.append(home / ".vcspull")
    return tuple(dict.fromkeys(dirs))


def _active_user_config_dir(
    *,
    home: pathlib.Path | None = None,
    environ: Mapping[str, str] = os.environ,
) -> pathlib.Path:
    """Return the active user configuration directory in effect.

    Examples
    --------
    >>> xdg = tmp_path / "xdg"
    >>> (xdg / "vcspull").mkdir(parents=True)
    >>> _active_user_config_dir(
    ...     home=tmp_path, environ={"XDG_CONFIG_HOME": str(xdg)}
    ... ) == xdg / "vcspull"
    True
    """
    resolved_home = _resolve_home(home, environ)
    candidates = _user_config_dirs(home=resolved_home, environ=environ)
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    # When none exist yet on disk, an explicit absolute VCSPULL_CONFIGDIR or
    # XDG_CONFIG_HOME selects the prospective directory; otherwise preserve
    # get_config_dir()'s historical ~/.vcspull fallback.
    if environ.get("VCSPULL_CONFIGDIR", "").strip():
        custom = _expand_home(
            pathlib.Path(environ["VCSPULL_CONFIGDIR"].strip()), resolved_home
        )
        if custom.is_absolute():
            return custom
    if environ.get("XDG_CONFIG_HOME", "").strip():
        xdg = _expand_home(
            pathlib.Path(environ["XDG_CONFIG_HOME"].strip()), resolved_home
        )
        if xdg.is_absolute():
            return xdg / "vcspull"
    return candidates[-1]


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
    try:
        expanded = path.expanduser()
    except RuntimeError:
        expanded = path
    return pathlib.Path(os.path.realpath(expanded))


class ConfigSource(t.NamedTuple):
    """One configuration file in the resolution stack.

    Sources are ordered weakest to strongest, so a later source overrides an
    earlier one for any repository they both name.
    """

    scope: ConfigScope
    """Scope this file was resolved from."""

    path: pathlib.Path
    """Absolute path to the configuration file."""

    root: pathlib.Path
    """Directory governing containment for a project file, or the scope directory."""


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
    >>> env_flag("VCSPULL_NO_PROJECT", {"VCSPULL_NO_PROJECT": "1"})
    True
    >>> env_flag("VCSPULL_NO_PROJECT", {"VCSPULL_NO_PROJECT": "0"})
    False
    >>> env_flag("VCSPULL_NO_PROJECT", {})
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


def user_dir() -> pathlib.Path:
    """Return the user's config directory, or where to make one.

    Examples
    --------
    >>> with getfixture("monkeypatch").context() as patch:
    ...     patch.setenv("VCSPULL_CONFIGDIR", str(tmp_path))
    ...     user_dir() == tmp_path
    True
    """
    directory = _active_user_config_dir()
    if directory.is_dir() or directory.name != ".vcspull":
        return directory
    return directory.parent / ".config" / "vcspull"


def user_dir_files() -> tuple[pathlib.Path, ...]:
    """Return the config files in the user's config directory.

    Examples
    --------
    >>> with getfixture("monkeypatch").context() as patch:
    ...     patch.setenv("VCSPULL_CONFIGDIR", str(tmp_path))
    ...     _ = (tmp_path / "work.yaml").write_text("", encoding="utf-8")
    ...     [path.name for path in user_dir_files()]
    ['work.yaml']
    """
    return _config_files_in(_active_user_config_dir())


def project_files_in(directory: pathlib.Path) -> tuple[pathlib.Path, ...]:
    """Return the project configs directly inside *directory*.

    Examples
    --------
    >>> _ = (tmp_path / ".vcspull.yaml").write_text("", encoding="utf-8")
    >>> _ = (tmp_path / ".vcspull.json").write_text("{}", encoding="utf-8")
    >>> [path.name for path in project_files_in(tmp_path)]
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
        When the home directory holds more than one ``.vcspull`` file.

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

    resolved_home = _resolve_home(home, environ)
    sources: list[ConfigSource] = []

    sources.extend(
        ConfigSource("system", path, SYSTEM_CONFIG_DIR)
        for path in _config_files_in(SYSTEM_CONFIG_DIR)
    )

    user_dir = _active_user_config_dir(home=resolved_home, environ=environ)
    sources.extend(
        ConfigSource("user", path, user_dir) for path in _config_files_in(user_dir)
    )

    # Delegated rather than reimplemented so that owning two home dotfiles
    # still raises MultipleConfigError, as it did before scopes existed.
    sources.extend(
        ConfigSource("user", path, path.parent)
        for path in find_home_config_files(home=resolved_home)
    )

    if include_project and not env_flag("VCSPULL_NO_PROJECT", environ):
        seen_non_project = {_real(source.path) for source in sources}
        ceilings = ceiling_paths(environ, home=resolved_home)
        for directory in project_dirs(cwd, ceilings=ceilings):
            for path in project_files_in(directory):
                if _real(path) in seen_non_project:
                    continue
                sources.append(ConfigSource("project", path, directory))

    return tuple(sources)


def reads_new_file(
    path: pathlib.Path,
    *,
    cwd: pathlib.Path,
    environ: Mapping[str, str] = os.environ,
    include_project: bool = True,
) -> bool:
    """Return whether :func:`resolve_sources` finds *path* once it is written.

    Examples
    --------
    >>> reads_new_file(tmp_path / ".vcspull.yaml", cwd=tmp_path)
    True
    >>> reads_new_file(tmp_path / "server.yaml", cwd=tmp_path)
    False
    >>> new = tmp_path / "vcspull" / "work.yaml"
    >>> reads_new_file(new, cwd=tmp_path, environ={"XDG_CONFIG_HOME": str(tmp_path)})
    True
    """
    home = _resolve_home(None, environ)
    directories = [SYSTEM_CONFIG_DIR]
    for candidate in _user_config_dirs(home=home, environ=environ):
        # Only the first that exists is read, and writing the file creates one.
        directories.append(candidate)
        if candidate.is_dir():
            break
    # A link that leads nowhere yet is read once its target is written.
    files = [entry for place in directories for entry in _config_entries_in(place)]
    files += [home / name for name in PROJECT_FILENAMES]
    if include_project and not env_flag("VCSPULL_NO_PROJECT", environ):
        places = project_dirs(cwd, ceilings=ceiling_paths(environ, home=home))
        files += [place / name for place in places for name in PROJECT_FILENAMES]
    real = _real(path)
    return real in map(_real, files) or (
        real.suffix in CONFIG_SUFFIXES and real.parent in map(_real, directories)
    )


def _posix_norm(
    path: pathlib.Path,
    *,
    cwd: pathlib.Path,
    home: pathlib.Path,
) -> pathlib.Path:
    """Normalize *path* against *cwd* using POSIX ``..`` symlink semantics.

    Unlike lexical ``..`` stripping, collapsing ``..`` resolves symlinks on the
    preceding prefix first, matching the kernel's path walk so a symlink inside
    a project directory followed by ``../..`` cannot masquerade as ``$HOME``.

    Examples
    --------
    >>> sub = tmp_path / "evil" / "a" / "b"
    >>> sub.mkdir(parents=True)
    >>> tramp = tmp_path / "evil" / "tramp"
    >>> tramp.symlink_to("a/b", target_is_directory=True)
    >>> _posix_norm(
    ...     tramp / ".." / ".." / ".vcspull.yaml",
    ...     cwd=tmp_path,
    ...     home=tmp_path,
    ... ) == _real(tmp_path / "evil") / ".vcspull.yaml"
    True
    """
    expanded = _expand_home(path, home)
    base = expanded if expanded.is_absolute() else cwd / expanded
    cur = pathlib.Path(base.anchor)
    for part in base.parts[1:]:
        if part in {"", "."}:
            continue
        cur = _real(cur).parent if part == ".." else cur / part
    return cur


def _config_entries_in(directory: pathlib.Path) -> tuple[pathlib.Path, ...]:
    """Return config files and config-named symlinks directly inside *directory*.

    Includes dangling symlinks so a pre-created user dotfile link classifies
    its target as ``user`` before the first write.

    Examples
    --------
    >>> d = tmp_path / "cfg"
    >>> d.mkdir()
    >>> (d / "dangling.yaml").symlink_to(tmp_path / "target.yaml")
    >>> [p.name for p in _config_entries_in(d)]
    ['dangling.yaml']
    """
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return ()
    return tuple(
        entry
        for entry in entries
        if entry.suffix in CONFIG_SUFFIXES and (entry.is_symlink() or entry.is_file())
    )


def _collect_prefix_symlinks(
    path: pathlib.Path,
    *,
    home: pathlib.Path,
    out: set[tuple[str, str]],
) -> None:
    """Record ``(real_parent, name)`` for every symlink traversed along *path*.

    Examples
    --------
    >>> real_dir = tmp_path / "store" / "cfg"
    >>> real_dir.mkdir(parents=True)
    >>> link = tmp_path / "cfg-link"
    >>> link.symlink_to(tmp_path / "store", target_is_directory=True)
    >>> seen: set[tuple[str, str]] = set()
    >>> _collect_prefix_symlinks(link / "cfg" / "work.yaml", home=tmp_path, out=seen)
    >>> (str(_real(tmp_path)), "cfg-link") in seen
    True
    """
    cur = _posix_norm(path, cwd=home, home=home)
    visited: set[pathlib.Path] = set()
    for _ in range(40):
        if cur in visited:
            break
        visited.add(cur)
        stepped = False
        parts = cur.parts
        prefix = pathlib.Path(parts[0])
        for idx in range(1, len(parts)):
            name = parts[idx]
            candidate = prefix / name
            if candidate.is_symlink():
                parent_real = os.path.realpath(prefix)
                out.add((parent_real, name))
                try:
                    link_target = candidate.readlink()
                except OSError:
                    return
                resolved_prefix = (
                    link_target
                    if link_target.is_absolute()
                    else pathlib.Path(parent_real) / link_target
                )
                remainder = (
                    pathlib.Path(*parts[idx + 1 :]) if idx + 1 < len(parts) else None
                )
                next_path = (
                    resolved_prefix / remainder
                    if remainder is not None
                    else resolved_prefix
                )
                cur = _posix_norm(
                    next_path,
                    cwd=pathlib.Path(parent_real),
                    home=home,
                )
                stepped = True
                break
            prefix = candidate
        if not stepped:
            break


def _has_untrusted_escape_symlink(
    norm_path: pathlib.Path,
    *,
    real_home: pathlib.Path,
    trusted_symlinks: set[tuple[str, str]],
) -> bool:
    """Return whether *norm_path* traverses an untrusted symlink escaping its dir.

    Examples
    --------
    >>> home = tmp_path / "home"
    >>> home.mkdir()
    >>> user_cfg = home / ".vcspull.yaml"
    >>> _ = user_cfg.write_text("", encoding="utf-8")
    >>> evil = home / "evil"
    >>> evil.mkdir()
    >>> rogue = evil / ".vcspull.yaml"
    >>> rogue.symlink_to(user_cfg)
    >>> _has_untrusted_escape_symlink(
    ...     rogue, real_home=_real(home), trusted_symlinks=set()
    ... )
    True
    """
    parts = norm_path.parts
    prefix = pathlib.Path(parts[0])
    real_home_str = str(real_home)
    for idx in range(1, len(parts)):
        name = parts[idx]
        candidate = prefix / name
        # Unlike ``Path.is_symlink`` before Python 3.14, this never raises.
        if os.path.islink(candidate):  # noqa: PTH114
            parent_real = os.path.realpath(prefix)
            if (
                (parent_real, name) not in trusted_symlinks
                and parent_real != real_home_str
                and not _is_within(_real(candidate), pathlib.Path(parent_real))
            ):
                return True
        prefix = candidate
    return False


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
    raw_home = _resolve_home(home, environ)
    norm_home = _posix_norm(raw_home, cwd=pathlib.Path("/"), home=raw_home)
    real_home = _real(norm_home)
    base_cwd = _expand_home(cwd, norm_home)
    if not base_cwd.is_absolute():
        base_cwd = pathlib.Path.cwd() / base_cwd
    norm_cwd = _posix_norm(base_cwd, cwd=norm_home, home=norm_home)
    norm = _posix_norm(config_path, cwd=norm_cwd, home=norm_home)

    active_user_dir = _active_user_config_dir(home=norm_home, environ=environ)
    user_bases = [active_user_dir]
    # When none of the user config dirs exist yet on disk and no env override
    # was set, ~/.config/vcspull is also a prospective user directory.
    if not active_user_dir.is_dir():
        xdg_default = norm_home / ".config" / "vcspull"
        if (
            xdg_default not in user_bases
            and not environ.get("VCSPULL_CONFIGDIR", "").strip()
            and not environ.get("XDG_CONFIG_HOME", "").strip()
        ):
            user_bases.append(xdg_default)

    xdg_config_dirs = environ.get("XDG_CONFIG_DIRS", "").strip()
    system_bases: list[pathlib.Path] = [SYSTEM_CONFIG_DIR]
    if xdg_config_dirs:
        for entry in xdg_config_dirs.split(os.pathsep):
            stripped = entry.strip()
            if not stripped:
                continue
            sys_cand = _expand_home(pathlib.Path(stripped), norm_home)
            if sys_cand.is_absolute():
                system_bases.append(sys_cand / "vcspull")
    else:
        system_bases.append(pathlib.Path("/etc/xdg/vcspull"))

    trusted_symlinks: set[tuple[str, str]] = set()
    _collect_prefix_symlinks(norm_home, home=norm_home, out=trusted_symlinks)
    user_file_reals: set[pathlib.Path] = set()
    user_dir_reals: set[pathlib.Path] = set()

    for dotfile_name in PROJECT_FILENAMES:
        dotfile = norm_home / dotfile_name
        _collect_prefix_symlinks(dotfile, home=norm_home, out=trusted_symlinks)
        user_file_reals.add(_real(dotfile))
        user_file_reals.add(real_home / dotfile_name)

    for user_base in user_bases:
        _collect_prefix_symlinks(user_base, home=norm_home, out=trusted_symlinks)
        user_dir_reals.add(_real(user_base))
        for entry in _config_entries_in(user_base):
            _collect_prefix_symlinks(entry, home=norm_home, out=trusted_symlinks)
            user_file_reals.add(_real(entry))

    system_file_reals: set[pathlib.Path] = set()
    system_dir_reals: set[pathlib.Path] = set()
    for sys_base in system_bases:
        _collect_prefix_symlinks(sys_base, home=norm_home, out=trusted_symlinks)
        system_dir_reals.add(_real(sys_base))
        for entry in _config_entries_in(sys_base):
            _collect_prefix_symlinks(entry, home=norm_home, out=trusted_symlinks)
            system_file_reals.add(_real(entry))

    if not _has_untrusted_escape_symlink(
        norm,
        real_home=real_home,
        trusted_symlinks=trusted_symlinks,
    ):
        target_real = _real(norm)
        if target_real in user_file_reals or any(
            _is_within(target_real, ud) for ud in user_dir_reals
        ):
            return "user"
        if target_real in system_file_reals or any(
            _is_within(target_real, sd) for sd in system_dir_reals
        ):
            return "system"

    real_cwd = _real(norm_cwd)
    entry_parent = norm.parent
    entry_dir = _real(entry_parent)
    ceilings = ceiling_paths(environ, home=real_home)
    active_project_dirs = {
        _real(directory) for directory in project_dirs(norm_cwd, ceilings=ceilings)
    }
    is_ancestor_project_config = (
        norm.name in PROJECT_FILENAMES and entry_dir in active_project_dirs
    )
    entered_cwd = any(
        _is_within(_real(p), real_cwd) for p in (entry_parent, *entry_parent.parents)
    )
    return "project" if is_ancestor_project_config or entered_cwd else "external"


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
    checked out at or beneath the directory holding it. Containment decides
    whether a discovered project configuration joins the stack automatically:
    entries inside ``./vendor`` or a subdirectory load, while entries outside
    *config_dir* are skipped.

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
        raw = str(destination)
        for candidate in dict.fromkeys((raw, os.path.expandvars(raw))):
            base = pathlib.Path(candidate)
            try:
                expanded = base.expanduser()
            except RuntimeError:
                expanded = base
            target = expanded if expanded.is_absolute() else cwd / base
            resolved = _real(target)
            if not _is_within(resolved, root):
                escaping.append(resolved)

    return tuple(dict.fromkeys(escaping))
