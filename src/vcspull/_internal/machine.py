"""Facts about the current machine, for ``if:`` conditions to compare with."""

from __future__ import annotations

import dataclasses
import getpass
import os
import socket
import types
from collections.abc import Mapping


@dataclasses.dataclass(frozen=True, kw_only=True)
class Machine:
    """What an ``if:`` condition can compare with.

    Attributes
    ----------
    env : Mapping[str, str]
        Environment variables, left out of the representation because they may
        hold secrets.
    hostname : str
        Name of the machine, empty when it has none.
    username : str
        Name of the current user, empty when it cannot be found.
    unix_groups : frozenset[str] | None
        Names of the Unix groups the process belongs to, or ``None`` on a system
        without Unix groups.

    Examples
    --------
    >>> env = {"API_TOKEN": "hunter2"}
    >>> Machine(env=env, hostname="laptop", username="ana", unix_groups=None)
    Machine(hostname='laptop', username='ana', unix_groups=None)
    """

    env: Mapping[str, str] = dataclasses.field(repr=False)
    hostname: str
    username: str
    unix_groups: frozenset[str] | None


def read_machine() -> Machine:
    """Return the facts of the machine and user running this process.

    Examples
    --------
    >>> read_machine().hostname == socket.gethostname()
    True
    """
    return Machine(
        env=types.MappingProxyType(dict(os.environ)),
        hostname=socket.gethostname(),
        username=_username(),
        unix_groups=_unix_groups(),
    )


def _username() -> str:
    """Return the login name, or an empty string when there is none.

    Examples
    --------
    >>> with getfixture("monkeypatch").context() as patch:
    ...     patch.setenv("LOGNAME", "ana")
    ...     _username()
    'ana'
    """
    try:
        return getpass.getuser()
    except (ImportError, KeyError, OSError):
        return ""


def _unix_groups() -> frozenset[str] | None:
    """Return the names ``id -Gn`` prints, or ``None`` without Unix groups.

    Examples
    --------
    >>> groups = _unix_groups()
    >>> groups is None or all(isinstance(name, str) for name in groups)
    True
    """
    try:
        import grp
    except ImportError:
        return None
    names: set[str] = set()
    for gid in {os.getegid(), *os.getgroups()}:
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError:
            continue  # a group id without a name, as in a container
    return frozenset(names)
