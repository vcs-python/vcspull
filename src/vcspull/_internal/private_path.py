from __future__ import annotations

import os
import pathlib
import re
import shlex
import typing as t

if t.TYPE_CHECKING:
    from typing import Self

    PrivatePathBase = pathlib.Path
else:
    PrivatePathBase = type(pathlib.Path())


class PrivatePath(PrivatePathBase):
    """Path subclass that hides the user's home directory in textual output.

    The class behaves like :class:`pathlib.Path`, but normalizes string and
    representation output to replace the current user's home directory with
    ``~``. This is useful when logging or displaying paths that should not leak
    potentially sensitive information.

    Examples
    --------
    >>> from pathlib import Path
    >>> home = Path.home()
    >>> PrivatePath(home)
    PrivatePath('~')
    >>> PrivatePath(home / "projects" / "vcspull")
    PrivatePath('~/projects/vcspull')
    >>> str(PrivatePath("/tmp/example"))
    '/tmp/example'
    >>> f'build dir: {PrivatePath(home / "build")}'
    'build dir: ~/build'
    >>> '{}'.format(PrivatePath(home / 'notes.txt'))
    '~/notes.txt'
    """

    def __new__(
        cls,
        *args: str | os.PathLike[str],
        **kwargs: object,
    ) -> Self:
        return super().__new__(cls, *args, **kwargs)

    @classmethod
    def _collapse_home(cls, value: str) -> str:
        """Collapse the user's home directory (and its realpath) to ``~``."""
        if value.startswith("~"):
            return value

        try:
            target_home = pathlib.Path.home().expanduser()
        except RuntimeError:
            return value
        if not str(target_home).strip() or not target_home.is_absolute():
            return value
        candidates = tuple(
            dict.fromkeys((str(target_home), os.path.realpath(target_home))),
        )

        separators = {os.sep}
        if os.altsep:
            separators.add(os.altsep)

        for candidate in candidates:
            if not candidate or candidate == os.sep:
                continue
            if value == candidate:
                return "~"
            for sep in separators:
                home_with_sep = candidate + sep
                if value.startswith(home_with_sep):
                    return "~" + value[len(candidate) :]

        return value

    def __str__(self) -> str:
        original = pathlib.Path.__str__(self)
        return self._collapse_home(original)

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}({str(self)!r})"


def mask_passwords(text: str) -> str:
    """Return *text* with the password of every URL in it as ``***``.

    Examples
    --------
    >>> mask_passwords("git clone https://me:token@example.org/flask.git")
    'git clone https://me:***@example.org/flask.git'
    >>> mask_passwords("ssh://git@example.org:22/flask.git")
    'ssh://git@example.org:22/flask.git'
    """
    return re.sub(r"(?<=://)([^/@:\s]*):[^/@\s]*@", r"\1:***@", text)


def hide_private(text: str) -> str:
    """Return *text* without passwords, and with the home directory as ``~``.

    Examples
    --------
    >>> home = pathlib.Path.home()
    >>> hide_private(f"git clone https://me:token@example.org/a.git {home}/code/a")
    'git clone https://me:***@example.org/a.git ~/code/a'
    >>> hide_private(f"{home}s/flask") == f"{home}s/flask"
    True
    """
    home = re.escape(str(pathlib.Path.home()))
    return re.sub(rf"(?<![\w/]){home}(?=/|\W|$)", "~", mask_passwords(text))


def shell_path(path: str | os.PathLike[str]) -> str:
    """Return *path* for a command to paste, with the home directory as ``~``.

    Examples
    --------
    >>> shell_path(pathlib.Path.home() / "code" / "flask")
    '~/code/flask'
    >>> shell_path(pathlib.Path.home() / "my code" / "flask")
    "~/'my code/flask'"
    """
    text = str(PrivatePath(path))
    home, separator, rest = text.partition("/")
    if home == "~":  # A shell does not expand a quoted ~.
        return home + separator + (shlex.quote(rest) if rest else "")
    return shlex.quote(text)


__all__ = ["PrivatePath", "hide_private", "mask_passwords", "shell_path"]
