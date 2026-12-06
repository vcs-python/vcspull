"""Bounded preview formatting and adaptive prefix-tree destination rollup."""

from __future__ import annotations

import collections.abc
import dataclasses
import os
import pathlib
import sys
import typing as t

from .private_path import collapse_home_path

INLINE_PREVIEW_LIMIT: t.Final[int] = 5
"""Maximum inline items rendered on a single diagnostic or error line."""

LIST_PREVIEW_LIMIT: t.Final[int] = 10
"""Maximum rows rendered in a multi-line terminal preview before summarizing."""

_MAX_HEADER_WIDTH: t.Final[int] = 80
"""Terminal column budget before splitting the trust-prompt header across two lines."""

_SENSITIVE_ROOT_SEGMENTS: t.Final[frozenset[str]] = frozenset(
    {
        "bin",
        "boot",
        "etc",
        "lib",
        "lib64",
        "proc",
        "root",
        "sbin",
        "sys",
        "usr",
        "var",
    }
)

RollupLevel: t.TypeAlias = t.Literal[0, 1, 2]
"""Detail level for escaping-destination summaries (2 = roots, 1 = dirs, 0 = leaves)."""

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


def _home_candidates(home: pathlib.Path | None) -> tuple[pathlib.Path, ...]:
    """Return expanded and symlink-resolved home paths for prefix matching."""
    target = (home or pathlib.Path.home()).expanduser()
    real = pathlib.Path(os.path.realpath(target))
    return tuple(dict.fromkeys((target, real)))


def _relative_to_home(
    path: pathlib.Path,
    home: pathlib.Path | None,
) -> tuple[str, ...] | None:
    """Return *path*'s parts relative to *home* (or its realpath), else ``None``."""
    for candidate in _home_candidates(home):
        if str(candidate) == os.sep:
            continue
        try:
            return path.relative_to(candidate).parts
        except ValueError:
            continue
    return None


def is_sensitive_destination(
    path: pathlib.Path,
    *,
    home: pathlib.Path | None = None,
) -> bool:
    """Return ``True`` when *path* targets dotfiles, home/root, or system dirs.

    Sensitive destinations sort ahead of ordinary bulk workspaces at every
    rollup level so decoy directories in ``/tmp`` or ``~/safe*`` cannot push
    targets such as ``~/.ssh`` or ``/etc/cron.d`` off-screen.

    Parameters
    ----------
    path : pathlib.Path
        Resolved escaping checkout destination.
    home : pathlib.Path, optional
        Home directory override for deterministic testing.

    Returns
    -------
    bool
        ``True`` if *path* touches a dot-segment, direct home/root entry, or
        system directory.

    Examples
    --------
    >>> h = pathlib.Path("/home/u")
    >>> is_sensitive_destination(pathlib.Path("/home/u/.ssh/evil"), home=h)
    True
    >>> is_sensitive_destination(pathlib.Path("/home/u/top_file"), home=h)
    True
    >>> is_sensitive_destination(pathlib.Path("/etc/cron.d/job"), home=h)
    True
    >>> is_sensitive_destination(pathlib.Path("/home/u/study/c/tmux"), home=h)
    False
    """
    rel_home = _relative_to_home(path, home)
    if rel_home is not None:
        return len(rel_home) <= 1 or any(part.startswith(".") for part in rel_home)

    parts = path.parts
    if len(parts) <= 2:
        return True
    if any(part.startswith(".") for part in parts[1:]):
        return True
    return parts[1] in _SENSITIVE_ROOT_SEGMENTS


def _bucket_spec(
    path: pathlib.Path,
    *,
    home: pathlib.Path | None = None,
) -> tuple[bool, str]:
    """Return ``(is_leaf_bucket, bucket_label)`` using pure :mod:`pathlib` parts."""
    rel_home = _relative_to_home(path, home)
    if rel_home is not None:
        if len(rel_home) <= 1:
            return True, collapse_home_path(path, home=home)
        return False, f"~/{rel_home[0]}"

    parts = path.parts
    if len(parts) <= 2:
        return True, str(path)

    for idx in range(1, len(parts) - 1):
        if parts[idx].startswith("."):
            return False, "/" + "/".join(parts[1 : idx + 1])

    if parts[1] in {"home", "Users"} and len(parts) >= 4:
        if len(parts) == 4:
            return True, "/" + "/".join(parts[1:4])
        return False, "/" + "/".join(parts[1:4])

    if len(parts) == 3:
        return False, f"/{parts[1]}"
    return False, f"/{parts[1]}/{parts[2]}"


def external_tree_bucket(
    path: pathlib.Path,
    *,
    home: pathlib.Path | None = None,
) -> str:
    """Compute the top-level external tree bucket label for an escaping *path*.

    Parameters
    ----------
    path : pathlib.Path
        Resolved escaping checkout destination.
    home : pathlib.Path, optional
        Home directory override for deterministic testing.

    Returns
    -------
    str
        Bucket prefix string without trailing slash.

    Examples
    --------
    >>> h = pathlib.Path("/home/u")
    >>> external_tree_bucket(pathlib.Path("/home/u/.ssh/evil"), home=h)
    '~/.ssh'
    >>> external_tree_bucket(pathlib.Path("/home/u/study/c/tmux"), home=h)
    '~/study'
    >>> external_tree_bucket(pathlib.Path("/home/u/top_repo"), home=h)
    '~/top_repo'
    >>> external_tree_bucket(pathlib.Path("/home/bob/.ssh/evil"), home=h)
    '/home/bob/.ssh'
    >>> external_tree_bucket(pathlib.Path("/home/bob/study/c/tmux"), home=h)
    '/home/bob/study'
    >>> external_tree_bucket(pathlib.Path("/etc/cron.d/job"), home=h)
    '/etc/cron.d'
    >>> external_tree_bucket(pathlib.Path("/opt/tool1"), home=h)
    '/opt'
    >>> external_tree_bucket(pathlib.Path("/root_repo"), home=h)
    '/root_repo'
    """
    _is_leaf, label = _bucket_spec(path, home=home)
    return label


@dataclasses.dataclass(frozen=True, slots=True)
class AdaptiveTreeRollup:
    """Two-level adaptive prefix-tree rollup for escaping destinations.

    Sensitive destinations (dotfiles, ``~/.ssh``, ``/etc``, direct home/root
    entries) sort ahead of ordinary workspaces, and low-cardinality targets sort
    ahead of bulk trees so needles remain visible on the first lines of both
    interactive prompts and non-interactive error messages.

    Attributes
    ----------
    leaf_lines : tuple[str, ...]
        Individual destination paths rendered with ``~`` home collapsing.
    parent_lines : tuple[str, ...]
        Level-1 workspace directory summaries sorted by sensitivity and count.
    bucket_lines : tuple[str, ...]
        Level-2 top-tree bucket summaries sorted by sensitivity and count.
    bucket_repo_counts : tuple[int, ...]
        Repository count represented by each entry in ``bucket_lines``.

    Examples
    --------
    >>> rollup = build_adaptive_tree_rollup(
    ...     [pathlib.Path("/home/u/.ssh/k"), pathlib.Path("/home/u/code/a")],
    ...     home=pathlib.Path("/home/u"),
    ... )
    >>> rollup.total_paths
    2
    >>> rollup.initial_tty_level
    0
    """

    leaf_lines: tuple[str, ...]
    parent_lines: tuple[str, ...]
    bucket_lines: tuple[str, ...]
    bucket_repo_counts: tuple[int, ...] = ()

    @property
    def total_paths(self) -> int:
        """Return total number of escaping destination paths.

        Examples
        --------
        >>> rollup = build_adaptive_tree_rollup(
        ...     [pathlib.Path("/opt/a"), pathlib.Path("/opt/b")],
        ...     home=pathlib.Path("/home/u"),
        ... )
        >>> rollup.total_paths
        2
        """
        return len(self.leaf_lines)

    @property
    def parent_dir_count(self) -> int:
        """Return number of Level-1 workspace directory entries.

        Examples
        --------
        >>> rollup = build_adaptive_tree_rollup(
        ...     [pathlib.Path("/opt/a"), pathlib.Path("/opt/b")],
        ...     home=pathlib.Path("/home/u"),
        ... )
        >>> rollup.parent_dir_count
        1
        """
        return len(self.parent_lines)

    @property
    def bucket_count(self) -> int:
        """Return number of distinct Level-2 external tree buckets.

        Examples
        --------
        >>> rollup = build_adaptive_tree_rollup(
        ...     [pathlib.Path("/opt/a"), pathlib.Path("/srv/b")],
        ...     home=pathlib.Path("/home/u"),
        ... )
        >>> rollup.bucket_count
        2
        """
        return len(self.bucket_lines)

    @property
    def initial_tty_level(self) -> RollupLevel:
        """Return initial TTY detail level based on path and directory counts.

        Examples
        --------
        >>> h = pathlib.Path("/home/u")
        >>> build_adaptive_tree_rollup([h / "a" / "r1"], home=h).initial_tty_level
        0
        >>> many_in_one = [h / "a" / f"r{i}" for i in range(12)]
        >>> build_adaptive_tree_rollup(many_in_one, home=h).initial_tty_level
        1
        """
        if len(self.leaf_lines) <= LIST_PREVIEW_LIMIT:
            return 0
        if len(self.parent_lines) <= LIST_PREVIEW_LIMIT:
            return 1
        return 2

    def tty_lines(self, level: RollupLevel) -> tuple[str, ...]:
        """Return lines to print in an interactive terminal at *level*.

        Examples
        --------
        >>> h = pathlib.Path("/home/u")
        >>> rollup = build_adaptive_tree_rollup([h / "code" / "flask"], home=h)
        >>> rollup.tty_lines(0)
        ('~/code/flask',)
        """
        if level == 0:
            return self.leaf_lines
        if level == 1:
            return self.parent_lines
        shown, remaining = slice_preview(self.bucket_lines, LIST_PREVIEW_LIMIT)
        if remaining > 0:
            omitted_repos = sum(self.bucket_repo_counts[LIST_PREVIEW_LIMIT:])
            if omitted_repos > 0:
                repo_noun = pluralize(omitted_repos, "repository", "repositories")
                more_roots = more_noun(remaining, "root")
                return (
                    *shown,
                    f"… and {more_roots} ({omitted_repos} {repo_noun})",
                )
            return (*shown, f"… and {more_noun(remaining, 'root')}")
        return tuple(shown)

    def tty_hint(self, level: RollupLevel) -> str | None:
        """Return drill-down hint line for *level*, or ``None`` at leaf level.

        Examples
        --------
        >>> h = pathlib.Path("/home/u")
        >>> rollup = build_adaptive_tree_rollup([h / "code" / "flask"], home=h)
        >>> rollup.tty_hint(0) is None
        True
        >>> many = [h / "code" / f"r{i}" for i in range(12)]
        >>> build_adaptive_tree_rollup(many, home=h).tty_hint(1)
        "(enter '?' to list all 12 paths)"
        """
        if level == 0:
            return None
        if level == 1 or len(self.parent_lines) == len(self.leaf_lines):
            return f"(enter '?' to list all {self.total_paths} paths)"
        return f"(enter '?' to list {self.parent_dir_count} workspace directories)"

    def next_tty_level(self, level: RollupLevel) -> RollupLevel:
        """Return the next finer detail level when the user enters ``?``.

        Examples
        --------
        >>> h = pathlib.Path("/home/u")
        >>> paths = [h / "s" / f"d{i}" / "r" for i in range(12)]
        >>> rollup = build_adaptive_tree_rollup(paths, home=h)
        >>> rollup.next_tty_level(2)
        0
        """
        if level == 2:
            return 0 if len(self.parent_lines) == len(self.leaf_lines) else 1
        return 0

    def non_tty_summary(self) -> str:
        """Return compact single-line summary for non-interactive errors.

        Examples
        --------
        >>> h = pathlib.Path("/home/u")
        >>> rollup = build_adaptive_tree_rollup([h / ".ssh" / "evil"], home=h)
        >>> rollup.non_tty_summary()
        '~/.ssh/evil'
        """
        if len(self.leaf_lines) <= INLINE_PREVIEW_LIMIT:
            return ", ".join(self.leaf_lines)
        shown, remaining = slice_preview(self.bucket_lines, INLINE_PREVIEW_LIMIT)
        head = ", ".join(shown)
        if remaining <= 0:
            return head
        omitted_repos = sum(self.bucket_repo_counts[INLINE_PREVIEW_LIMIT:])
        if omitted_repos > 0:
            repo_noun = pluralize(omitted_repos, "repository", "repositories")
            return (
                f"{head} (+{more_noun(remaining, 'root')}, {omitted_repos} {repo_noun})"
            )
        return f"{head} (+{more_noun(remaining, 'root')})"


def _format_wildcard_dir(dir_label: str, count: int) -> str:
    """Render ``<dir>/* (<count> repositories)`` without producing ``//*``."""
    prefix = "" if dir_label == "/" else dir_label.rstrip("/")
    return f"{prefix}/* ({count} {pluralize(count, 'repository', 'repositories')})"


def build_adaptive_tree_rollup(
    escaping: collections.abc.Sequence[pathlib.Path],
    *,
    home: pathlib.Path | None = None,
) -> AdaptiveTreeRollup:
    """Construct an :class:`AdaptiveTreeRollup` from *escaping* paths.

    Parameters
    ----------
    escaping : Sequence[pathlib.Path]
        Resolved destination paths outside a project configuration's root.
    home : pathlib.Path, optional
        Home directory override for deterministic testing.

    Returns
    -------
    AdaptiveTreeRollup
        Precomputed Level 0, Level 1, and Level 2 representations.

    Examples
    --------
    >>> h = pathlib.Path("/home/u")
    >>> paths = [
    ...     *(
    ...         pathlib.Path(f"/home/u/study/d{i:02d}/r{j}")
    ...         for i in range(12)
    ...         for j in range(2)
    ...     ),
    ...     pathlib.Path("/home/u/.ssh/evil_key"),
    ...     pathlib.Path("/home/u/work/py/a"),
    ...     pathlib.Path("/home/u/work/py/b"),
    ... ]
    >>> rollup = build_adaptive_tree_rollup(paths, home=h)
    >>> rollup.initial_tty_level
    2
    >>> rollup.tty_lines(2)[0]
    '~/.ssh/evil_key'
    >>> rollup.non_tty_summary().split(", ")
    ['~/.ssh/evil_key', '~/work/py/* (2 repositories)',
     '~/study/* (24 repositories across 12 directories)']
    """
    leaf_entries: list[tuple[int, str]] = [
        (
            0 if is_sensitive_destination(path, home=home) else 1,
            collapse_home_path(path, home=home),
        )
        for path in escaping
    ]
    leaf_lines = tuple(
        label
        for _prio, label in sorted(
            leaf_entries,
            key=lambda item: (item[0], item[1]),
        )
    )

    # Keep direct children of ``~`` and ``/`` as individual entries at Level 1
    # so Level 2 -> Level 1 -> Level 0 never collapses previously visible leaves.
    by_parent: dict[tuple[bool, str], list[pathlib.Path]] = {}
    for path in escaping:
        parent_label = collapse_home_path(path.parent, home=home)
        if parent_label in {"~", "/"}:
            parent_key = (True, collapse_home_path(path, home=home))
        else:
            parent_key = (False, parent_label)
        by_parent.setdefault(parent_key, []).append(path)

    parent_entries: list[tuple[int, int, str, str]] = []
    for (is_direct_leaf, key_label), group in by_parent.items():
        prio = (
            0
            if any(is_sensitive_destination(member, home=home) for member in group)
            else 1
        )
        if is_direct_leaf or len(group) == 1:
            rendered = collapse_home_path(group[0], home=home)
        else:
            rendered = _format_wildcard_dir(key_label, len(group))
        parent_entries.append((prio, len(group), key_label, rendered))
    parent_entries.sort(key=lambda item: (item[0], item[1], item[2]))
    parent_lines = tuple(rendered for _prio, _count, _key, rendered in parent_entries)

    by_bucket: dict[tuple[bool, str], list[pathlib.Path]] = {}
    for path in escaping:
        spec = _bucket_spec(path, home=home)
        by_bucket.setdefault(spec, []).append(path)

    bucket_entries: list[tuple[int, int, str, str]] = []
    for (is_leaf_bucket, bucket), group in by_bucket.items():
        repo_count = len(group)
        prio = (
            0
            if any(is_sensitive_destination(member, home=home) for member in group)
            else 1
        )
        distinct_parents = dict.fromkeys(
            collapse_home_path(member.parent, home=home) for member in group
        )
        dir_count = len(distinct_parents)
        if is_leaf_bucket or repo_count == 1:
            rendered = collapse_home_path(group[0], home=home)
        elif dir_count == 1:
            only_parent = next(iter(distinct_parents))
            rendered = _format_wildcard_dir(only_parent, repo_count)
        else:
            prefix = "" if bucket == "/" else bucket.rstrip("/")
            rendered = (
                f"{prefix}/* ({repo_count} repositories across {dir_count} directories)"
            )
        bucket_entries.append((prio, repo_count, bucket, rendered))
    bucket_entries.sort(key=lambda item: (item[0], item[1], item[2]))
    bucket_lines = tuple(
        rendered for _prio, _count, _bucket, rendered in bucket_entries
    )
    bucket_repo_counts = tuple(
        count for _prio, count, _bucket, _rendered in bucket_entries
    )

    return AdaptiveTreeRollup(
        leaf_lines=leaf_lines,
        parent_lines=parent_lines,
        bucket_lines=bucket_lines,
        bucket_repo_counts=bucket_repo_counts,
    )


def prompt_escaping_trust(
    config_display: str,
    rollup: AdaptiveTreeRollup,
    *,
    stream: t.TextIO | None = None,
    prompt_fn: collections.abc.Callable[[], str] | None = None,
) -> str:
    """Render *rollup* to *stream* and run the progressive ``[y/N/always/?]`` prompt.

    Both the rollup banner and the prompt text are written to *stream*
    (:data:`sys.stderr` by default) so machine-readable ``--json`` and
    ``--ndjson`` output on :data:`sys.stdout` stays uncontaminated. Entering
    ``?`` drills down one level (roots -> directories -> leaves); entering
    ``??`` jumps straight to leaf paths. ``EOFError`` emits a newline to
    *stream* and returns ``""``.

    Parameters
    ----------
    config_display : str
        Display path of the configuration file requesting trust.
    rollup : AdaptiveTreeRollup
        Precomputed destination summary for the escaping paths.
    stream : TextIO, optional
        Output stream for the warning banner and prompt text. Defaults to
        :data:`sys.stderr` at call time.
    prompt_fn : Callable[[], str], optional
        Line reader invoked after flushing the prompt text to *stream*.
        Defaults to zero-argument :func:`input` at call time so test
        ``monkeypatch.setattr("builtins.input", ...)`` hooks remain effective
        without writing prompt text to :data:`sys.stdout`.

    Returns
    -------
    str
        Lowercased, stripped user answer (``""`` on ``EOFError``).

    Examples
    --------
    >>> import io
    >>> out = io.StringIO()
    >>> rollup = build_adaptive_tree_rollup(
    ...     [pathlib.Path("/home/u/.ssh/evil")],
    ...     home=pathlib.Path("/home/u"),
    ... )
    >>> prompt_escaping_trust(
    ...     "~/proj/.vcspull.yaml",
    ...     rollup,
    ...     stream=out,
    ...     prompt_fn=lambda: "n",
    ... )
    'n'
    >>> "~/.ssh/evil" in out.getvalue()
    True
    >>> out.getvalue().endswith("  Trust this config? [y/N/always] ")
    True
    """
    target_stream = sys.stderr if stream is None else stream
    read_prompt = input if prompt_fn is None else prompt_fn

    noun_clause = (
        "repositories"
        if rollup.total_paths == 1
        else f"{rollup.total_paths} repositories"
    )
    single_header = (
        f"! {config_display} would check {noun_clause} out outside its directory:"
    )
    if len(single_header) <= _MAX_HEADER_WIDTH:
        print(single_header, file=target_stream)
    else:
        print(f"! {config_display}", file=target_stream)
        print(
            f"  would check {noun_clause} out outside its directory:",
            file=target_stream,
        )

    level: RollupLevel = rollup.initial_tty_level
    while True:
        for line in rollup.tty_lines(level):
            print(f"    {line}", file=target_stream)
        hint = rollup.tty_hint(level)
        if hint is not None:
            print(f"    {hint}", file=target_stream)
            prompt = "  Trust this config? [y/N/always/?] "
        else:
            prompt = "  Trust this config? [y/N/always] "
        target_stream.write(prompt)
        target_stream.flush()
        try:
            raw_answer = read_prompt()
        except EOFError:
            target_stream.write("\n")
            target_stream.flush()
            return ""
        answer = raw_answer.strip().lower()
        if level > 0 and answer == "??":
            level = 0
            continue
        if level > 0 and answer == "?":
            level = rollup.next_tty_level(level)
            continue
        return answer
