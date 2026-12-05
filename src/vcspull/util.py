"""Utility functions for vcspull."""

from __future__ import annotations

import collections.abc
import os
import pathlib
import typing as t

LEGACY_CONFIG_DIR = pathlib.Path("~/.vcspull/").expanduser()  # remove dupes of this


def expand_home(path: pathlib.Path, home: pathlib.Path) -> pathlib.Path:
    """Expand leading ``~`` or ``~/...`` in *path* against *home*.

    Parameters
    ----------
    path : pathlib.Path
        Path that may begin with ``~``.
    home : pathlib.Path
        Directory to substitute for ``~``.

    Returns
    -------
    pathlib.Path
        Expanded path.

    Examples
    --------
    >>> expand_home(pathlib.Path("~"), pathlib.Path("/Users/alice"))
    PosixPath('/Users/alice')
    >>> expand_home(pathlib.Path("~/.vcspull.yaml"), pathlib.Path("/Users/alice"))
    PosixPath('/Users/alice/.vcspull.yaml')
    >>> expand_home(pathlib.Path("/etc/vcspull"), pathlib.Path("/Users/alice"))
    PosixPath('/etc/vcspull')
    """
    resolved_home = home.expanduser()
    parts = path.parts
    if parts and parts[0] == "~":
        return resolved_home.joinpath(*parts[1:])
    return path.expanduser()


def resolve_home(
    home: pathlib.Path | None = None,
    environ: collections.abc.Mapping[str, str] | None = None,
) -> pathlib.Path:
    """Resolve the active user home directory from *home*, *environ*, or OS state.

    Parameters
    ----------
    home : pathlib.Path, optional
        Explicit home directory override.
    environ : Mapping[str, str], optional
        Environment mapping inspected when *home* is ``None``.

    Returns
    -------
    pathlib.Path
        Expanded home directory path.

    Examples
    --------
    >>> resolve_home(pathlib.Path("/custom/home"))
    PosixPath('/custom/home')
    >>> resolve_home(None, {"HOME": "/env/home"})
    PosixPath('/env/home')
    """
    if home is not None:
        return home.expanduser()
    if environ is not None:
        env_home = environ.get("HOME", "").strip()
        if env_home:
            return pathlib.Path(env_home).expanduser()
    return pathlib.Path.home()


def user_config_dirs(
    *,
    home: pathlib.Path | None = None,
    environ: collections.abc.Mapping[str, str] | None = None,
) -> tuple[pathlib.Path, ...]:
    """Return candidate user configuration directories in precedence order.

    Empty or whitespace-only ``VCSPULL_CONFIGDIR`` and ``XDG_CONFIG_HOME``
    values are ignored so ``Path("")`` never resolves to the working directory.

    Parameters
    ----------
    home : pathlib.Path, optional
        Home directory to resolve ``~`` and default config locations against.
    environ : Mapping[str, str], optional
        Environment mapping to inspect. Defaults to :data:`os.environ`.

    Returns
    -------
    tuple of pathlib.Path
        Ordered candidate directories: optional ``VCSPULL_CONFIGDIR``,
        ``XDG_CONFIG_HOME/vcspull`` (or ``~/.config/vcspull``), and
        ``~/.vcspull``.

    Examples
    --------
    >>> user_config_dirs(
    ...     home=pathlib.Path("/home/u"),
    ...     environ={"VCSPULL_CONFIGDIR": "", "XDG_CONFIG_HOME": "   "},
    ... )
    (PosixPath('/home/u/.config/vcspull'), PosixPath('/home/u/.vcspull'))
    >>> user_config_dirs(
    ...     home=pathlib.Path("/home/u"),
    ...     environ={"VCSPULL_CONFIGDIR": "~/c", "XDG_CONFIG_HOME": "/x"},
    ... )
    (PosixPath('/home/u/c'), PosixPath('/x/vcspull'), PosixPath('/home/u/.vcspull'))
    """
    env = os.environ if environ is None else environ
    resolved_home = resolve_home(home, environ)

    dirs: list[pathlib.Path] = []
    vcspull_configdir = env.get("VCSPULL_CONFIGDIR", "").strip()
    if vcspull_configdir:
        dirs.append(expand_home(pathlib.Path(vcspull_configdir), resolved_home))

    xdg_config_home = env.get("XDG_CONFIG_HOME", "").strip()
    if xdg_config_home:
        dirs.append(
            expand_home(pathlib.Path(xdg_config_home), resolved_home) / "vcspull",
        )
    else:
        dirs.append(resolved_home / ".config" / "vcspull")

    dirs.append(resolved_home / ".vcspull")
    return tuple(dirs)


def get_config_dir(
    *,
    home: pathlib.Path | None = None,
    environ: collections.abc.Mapping[str, str] | None = None,
) -> pathlib.Path:
    """Return the active user configuration directory.

    Checks ``VCSPULL_CONFIGDIR`` first, then ``XDG_CONFIG_HOME/vcspull`` (or
    ``~/.config/vcspull`` when ``XDG_CONFIG_HOME`` is unset), and finally
    ``~/.vcspull``, returning the first directory that exists or ``~/.vcspull``
    when none exist yet.

    Parameters
    ----------
    home : pathlib.Path, optional
        Home directory to resolve default config directories against.
    environ : Mapping[str, str], optional
        Environment mapping to inspect. Defaults to :data:`os.environ`.

    Returns
    -------
    pathlib.Path
        Expanded path to the vcspull configuration directory.

    Examples
    --------
    >>> xdg = tmp_path / "xdg"
    >>> (xdg / "vcspull").mkdir(parents=True)
    >>> env = {"XDG_CONFIG_HOME": str(xdg)}
    >>> get_config_dir(home=tmp_path, environ=env) == xdg / "vcspull"
    True
    """
    candidates = user_config_dirs(home=home, environ=environ)
    for path in candidates:
        if path.is_dir():
            return path

    # Return last path as default if none of the previous ones matched
    return candidates[-1]


T = t.TypeVar("T", bound=collections.abc.MutableMapping[str, object])


def update_dict(
    d: T,
    u: collections.abc.Mapping[str, object],
) -> T:
    """Return updated dict.

    Parameters
    ----------
    d : dict
    u : dict

    Returns
    -------
    dict :
        Updated dictionary

    Notes
    -----
    Thanks: http://stackoverflow.com/a/3233356
    """
    for k, v in u.items():
        if isinstance(v, collections.abc.Mapping):
            current = d.get(k)
            if isinstance(current, collections.abc.MutableMapping):
                r = update_dict(
                    current,
                    t.cast("collections.abc.Mapping[str, object]", v),
                )
            elif isinstance(current, collections.abc.Mapping):
                r = update_dict(
                    dict(current),
                    t.cast("collections.abc.Mapping[str, object]", v),
                )
            else:
                r = update_dict({}, t.cast("collections.abc.Mapping[str, object]", v))
            d[k] = r
        else:
            d[k] = v
    return d
