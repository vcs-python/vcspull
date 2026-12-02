from __future__ import annotations

import os
import pathlib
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
    def _collapse_home(
        cls,
        value: str,
        *,
        home: pathlib.Path | None = None,
    ) -> str:
        """Collapse the user's home directory (and its realpath) to ``~``."""
        if value.startswith("~"):
            return value

        target_home = (home or pathlib.Path.home()).expanduser()
        candidates = tuple(
            dict.fromkeys((str(target_home), os.path.realpath(target_home)))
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


def collapse_home_path(
    path: pathlib.Path,
    *,
    home: pathlib.Path | None = None,
) -> str:
    """Return *path* rendered with *home* (or its realpath) collapsed to ``~``.

    Parameters
    ----------
    path : pathlib.Path
        Filesystem path to format for display.
    home : pathlib.Path, optional
        Home directory override. Defaults to :meth:`pathlib.Path.home`.

    Returns
    -------
    str
        Display string with leading home prefix replaced by ``~``.

    Examples
    --------
    >>> real_home = tmp_path / "real" / "u"
    >>> real_home.mkdir(parents=True)
    >>> link_home = tmp_path / "u"
    >>> link_home.symlink_to(real_home, target_is_directory=True)
    >>> collapse_home_path(real_home / ".ssh" / "id_ed25519", home=link_home)
    '~/.ssh/id_ed25519'
    """
    if home is None:
        return str(PrivatePath(path))
    return PrivatePath._collapse_home(str(path), home=home)


__all__ = ["PrivatePath", "collapse_home_path"]
