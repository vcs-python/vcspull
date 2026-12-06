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


__all__ = ["PrivatePath"]
