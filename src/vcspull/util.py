"""Utility functions for vcspull."""

from __future__ import annotations

import os
import pathlib
import sys
import typing as t
import weakref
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


#: Streams whose reader closed the pipe, so nobody sees what is written to them.
_discarded: weakref.WeakSet[t.TextIO] = weakref.WeakSet()


def _write(stream: t.TextIO | None, text: str) -> bool:
    r"""Write *text* to *stream* at once; return whether anyone can read it.

    Once the reader has closed the pipe, the buffered text and later writes go
    nowhere, instead of failing again at exit.

    Examples
    --------
    >>> reader, writer = os.pipe()
    >>> stream = os.fdopen(writer, "w")
    >>> _write(stream, "flask\n")
    True
    >>> os.close(reader)
    >>> _write(stream, "click\n"), _write(stream, "jinja\n")
    (False, False)
    >>> stream.close()
    """
    if stream is None:
        return False
    try:
        stream.write(text)
        stream.flush()
    except BrokenPipeError:
        _discard(stream)
    return stream not in _discarded


def _discard(stream: t.TextIO) -> None:
    r"""Drop everything written to *stream* from now on.

    Examples
    --------
    >>> reader, writer = os.pipe()
    >>> with os.fdopen(writer, "w") as stream:
    ...     _discard(stream)
    ...     _ = stream.write("flask\n")
    >>> os.read(reader, 9)
    b''
    >>> os.close(reader)
    """
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, stream.fileno())
    finally:
        os.close(devnull)
    _discarded.add(stream)


def discard_stdout() -> None:
    """Drop everything written to standard output from now on.

    Call this when the reader of a pipe has closed it. The buffered text and
    later writes then go nowhere, instead of failing again at exit.
    """
    _discard(sys.stdout)


def write_stdout(text: str) -> bool:
    r"""Write *text* to standard output at once.

    A reader such as ``head`` may close the pipe early. That does not stop the
    command, which may still have repositories to sync; the rest of its output
    is dropped.

    Returns
    -------
    bool
        ``False`` once the reader has closed the pipe.

    Examples
    --------
    >>> write_stdout("flask\n")
    flask
    True
    """
    return _write(sys.stdout, text)


def write_stderr(text: str) -> bool:
    r"""Write *text* to standard error at once, as :func:`write_stdout` does.

    With ``2>&1 | head`` both streams lose their reader, and an error that
    cannot be printed must not change the exit status.

    Examples
    --------
    >>> import contextlib, io
    >>> with contextlib.redirect_stderr(io.StringIO()) as stderr:
    ...     write_stderr("vcspull: flask\n")
    True
    >>> stderr.getvalue()
    'vcspull: flask\n'
    """
    return _write(sys.stderr, text)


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
