"""Bounded preview formatting helpers for large-manifest terminal output."""

from __future__ import annotations

import collections.abc
import typing as t

INLINE_PREVIEW_LIMIT: t.Final[int] = 5
"""Maximum inline items rendered on a single diagnostic or error line."""

LIST_PREVIEW_LIMIT: t.Final[int] = 10
"""Maximum rows rendered in a multi-line terminal preview before summarizing."""

_ItemT = t.TypeVar("_ItemT")


def pluralize(count: int, singular: str, plural: str | None = None) -> str:
    """Return the singular or plural noun for *count*.

    Parameters
    ----------
    count : int
        Item count to inflect for.
    singular : str
        Singular noun (for example ``"entry"`` or ``"root"``).
    plural : str, optional
        Irregular plural noun (for example ``"entries"``).

    Returns
    -------
    str
        Inflected noun without the numeric count.

    Examples
    --------
    >>> pluralize(1, "entry", "entries")
    'entry'
    >>> pluralize(4, "entry", "entries")
    'entries'
    >>> pluralize(2, "root")
    'roots'
    """
    return singular if count == 1 else (plural or f"{singular}s")


def more_noun(remaining: int, singular: str, plural: str | None = None) -> str:
    """Format a trailing count with an inflected noun.

    Parameters
    ----------
    remaining : int
        Number of omitted items.
    singular : str
        Singular noun (for example ``"entry"`` or ``"root"``).
    plural : str, optional
        Plural noun when irregular (for example ``"entries"``).

    Returns
    -------
    str
        Count followed by the inflected noun.

    Examples
    --------
    >>> more_noun(1, "entry", "entries")
    '1 more entry'
    >>> more_noun(4, "entry", "entries")
    '4 more entries'
    >>> more_noun(2, "root")
    '2 more roots'
    """
    return f"{remaining} more {pluralize(remaining, singular, plural)}"


def slice_preview(
    items: collections.abc.Sequence[_ItemT],
    limit: int = LIST_PREVIEW_LIMIT,
) -> tuple[collections.abc.Sequence[_ItemT], int]:
    """Split *items* into a bounded head slice and omitted item count.

    Parameters
    ----------
    items : Sequence[_ItemT]
        Full sequence to bound.
    limit : int
        Maximum items to keep in the head slice. Negative values clamp to ``0``.

    Returns
    -------
    tuple[Sequence[_ItemT], int]
        ``(shown_items, remaining_count)``.

    Examples
    --------
    >>> slice_preview(["a", "b", "c"], limit=5)
    (['a', 'b', 'c'], 0)
    >>> slice_preview(["a", "b", "c", "d"], limit=2)
    (['a', 'b'], 2)
    >>> slice_preview(["a", "b"], limit=-1)
    ([], 2)
    """
    clamped = max(limit, 0)
    return items[:clamped], max(len(items) - clamped, 0)


def format_inline_preview(
    items: collections.abc.Sequence[str],
    *,
    limit: int = INLINE_PREVIEW_LIMIT,
    noun: str | None = None,
    plural: str | None = None,
) -> str:
    """Join *items* with commas and append ``(+N more ...)`` when truncated.

    Parameters
    ----------
    items : Sequence[str]
        Rendered labels to join.
    limit : int
        Maximum items shown inline before summarizing.
    noun : str, optional
        Optional singular noun appended to ``+N more``.
    plural : str, optional
        Optional irregular plural for *noun*.

    Returns
    -------
    str
        Single-line comma-separated preview.

    Examples
    --------
    >>> format_inline_preview(["a", "b", "c"], limit=2)
    'a, b (+1 more)'
    >>> format_inline_preview(["r1", "r2", "r3"], limit=2, noun="root")
    'r1, r2 (+1 more root)'
    >>> format_inline_preview(["r1", "r2", "r3", "r4"], limit=2, noun="root")
    'r1, r2 (+2 more roots)'
    """
    shown, remaining = slice_preview(items, limit)
    head = ", ".join(shown)
    if remaining <= 0:
        return head
    if noun is None:
        return f"{head} (+{remaining} more)"
    return f"{head} (+{more_noun(remaining, noun, plural)})"
