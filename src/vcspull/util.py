"""Utility functions for vcspull."""

from __future__ import annotations

import os
import pathlib
import sys
import typing as t
from collections.abc import Mapping, MutableMapping

from . import exc

LEGACY_CONFIG_DIR = pathlib.Path("~/.vcspull/").expanduser()  # remove dupes of this


def get_config_dir() -> pathlib.Path:
    """Return vcspull configuration directory.

    ``VCSPULL_CONFIGDIR`` environmental variable has precedence if set to an
    absolute (or ``~``-prefixed) path. Next, ``$XDG_CONFIG_HOME/vcspull`` (when
    absolute) or ``~/.config/vcspull`` is checked, falling back to
    ``~/.vcspull``.

    Returns
    -------
    pathlib.Path
        Expanded path to the vcspull configuration directory.

    Examples
    --------
    >>> isinstance(get_config_dir(), pathlib.Path)
    True
    """
    from ._internal.scopes import _active_user_config_dir

    return _active_user_config_dir(home=None, environ=os.environ)


def expand_user(path: pathlib.Path) -> pathlib.Path:
    """Return *path* with a leading ``~`` or ``~user`` replaced by that home.

    Raises
    ------
    vcspull.exc.UnknownHomeError
        When the user does not exist on this machine.

    Examples
    --------
    >>> expand_user(pathlib.Path("/srv/code"))
    PosixPath('/srv/code')
    >>> expand_user(pathlib.Path("~nosuchuser/code"))
    Traceback (most recent call last):
    ...
    vcspull.exc.UnknownHomeError: no home directory for '~nosuchuser/code'
    """
    try:
        return path.expanduser()
    except RuntimeError as error:
        raise exc.UnknownHomeError(str(path)) from error


def discard_stdout() -> None:
    """Drop everything written to standard output from now on.

    Call this when the reader of a pipe has closed it. The buffered text and
    later writes then go nowhere, instead of failing again at exit.
    """
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, sys.stdout.fileno())
    finally:
        os.close(devnull)


def write_stdout(text: str) -> None:
    r"""Write *text* to standard output at once.

    A reader such as ``head`` may close the pipe early. That does not stop the
    command, which may still have repositories to sync; the rest of its output
    is dropped.

    Examples
    --------
    >>> write_stdout("flask\n")
    flask
    """
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except BrokenPipeError:
        discard_stdout()


T = t.TypeVar("T", bound=MutableMapping[str, object])


def update_dict(
    d: T,
    u: Mapping[str, object],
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
        if isinstance(v, Mapping):
            current = d.get(k)
            if isinstance(current, MutableMapping):
                r = update_dict(current, t.cast("Mapping[str, object]", v))
            elif isinstance(current, Mapping):
                r = update_dict(dict(current), t.cast("Mapping[str, object]", v))
            else:
                r = update_dict({}, t.cast("Mapping[str, object]", v))
            d[k] = r
        else:
            d[k] = v
    return d
