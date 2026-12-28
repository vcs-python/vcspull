"""Worktree management CLI for vcspull."""

from __future__ import annotations

import argparse
import collections.abc
import contextlib
import dataclasses
import functools
import pathlib
import sys
import typing as t

from vcspull import exc
from vcspull._internal.private_path import PrivatePath, hide_private
from vcspull._internal.sync import (
    format_recovery_lines,
    login_hint,
    sync_result_data,
)
from vcspull._internal.sync_process import CancelFlag, defer_sigint
from vcspull._internal.worktree_sync import (
    WorktreeAction,
    WorktreeInterrupted,
    WorktreePlanEntry,
    WorktreeSyncResult,
    failed_worktree_plan,
    find_orphaned_worktrees,
    left_commits_text,
    plan_worktree_sync,
    reason_to_keep_worktree,
    remove_worktree,
    sync_all_worktrees,
)
from vcspull.config import (
    check_entry_homes,
    expand_dir,
    load_scoped_configs,
    record_real_paths,
)
from vcspull.types import WorktreeConfigDict
from vcspull.util import write_stderr

from ._colors import Colors, get_color_mode
from ._output import OutputFormatter, OutputMode, ask, get_output_mode, repo_label
from ._workspaces import (
    TERMS_HELP,
    add_group_argument,
    drop_skipped,
    explain_selection,
    narrow_repos,
    select_repos,
)
from .status import (
    DEFAULT_STATUS_CONCURRENCY,
    DEFAULT_STATUS_TIMEOUT,
    map_in_threads,
)

if t.TYPE_CHECKING:
    from vcspull.types import ConfigDict

    from ._output import JsonValue


WORKTREE_SYMBOLS: dict[WorktreeAction, str] = {
    WorktreeAction.CREATE: "+",
    WorktreeAction.UPDATE: "~",
    WorktreeAction.UNCHANGED: "✓",
    WorktreeAction.BLOCKED: "⚠",
    WorktreeAction.ERROR: "✗",
}


def create_worktree_subparser(
    parser: argparse.ArgumentParser, scope_parent: argparse.ArgumentParser
) -> None:
    """Create ``vcspull worktree`` argument subparser.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        The parser to configure
    scope_parent : argparse.ArgumentParser
        Shared ``--no-project`` parent parser
    """
    from .sync import _DEFAULT_REPO_TIMEOUT_SECONDS, _positive_int_arg

    subparsers = parser.add_subparsers(dest="worktree_action")

    # List subcommand
    list_parser = subparsers.add_parser(
        "list",
        help="list configured worktrees and their status",
        parents=[scope_parent],
    )
    _add_common_args(list_parser)

    # Sync subcommand
    sync_parser = subparsers.add_parser(
        "sync",
        help="create or update worktrees",
        parents=[scope_parent],
    )
    _add_common_args(sync_parser)
    sync_parser.add_argument(
        "--timeout",
        type=_positive_int_arg,
        default=None,
        metavar="SECONDS",
        help=(
            "per-worktree deadline (default: VCSPULL_SYNC_TIMEOUT_SECONDS or "
            f"{_DEFAULT_REPO_TIMEOUT_SECONDS})"
        ),
    )
    sync_parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="preview what would be synced without making changes",
    )

    sync_parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="authorize configured dirty: discard policies",
    )

    # Prune subcommand
    prune_parser = subparsers.add_parser(
        "prune",
        help="remove worktrees not in configuration",
        parents=[scope_parent],
    )
    _add_common_args(prune_parser)
    prune_parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="preview what would be pruned without making changes",
    )
    prune_parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="remove without asking (needed without a terminal, and with --json)",
    )


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    """Add common arguments to worktree subparsers.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        The subparser to add arguments to.
    """
    parser.add_argument(
        "-f",
        "--file",
        dest="config",
        metavar="FILE",
        help="path to config file (replaces the resolved scope stack)",
    )
    parser.add_argument(
        "-w",
        "--workspace",
        "--workspace-root",
        dest="workspace_root",
        metavar="DIR",
        help="filter by workspace root directory",
    )
    add_group_argument(parser)
    parser.add_argument(
        "repo_patterns",
        metavar="term",
        nargs="*",
        help=TERMS_HELP,
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="output_json",
        help="output as JSON",
    )
    parser.add_argument(
        "--ndjson",
        action="store_true",
        dest="output_ndjson",
        help="output as NDJSON (one JSON per line)",
    )
    parser.add_argument(
        "--color",
        choices=["auto", "always", "never"],
        default="auto",
        help="when to use colors (default: auto)",
    )


def handle_worktree_command(args: argparse.Namespace) -> None:
    """Handle the vcspull worktree command.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed command line arguments.
    """
    if args.worktree_action is None:
        print("Usage: vcspull worktree {list,sync,prune} [options]")
        return

    # Load configs
    config_path = pathlib.Path(args.config) if args.config else None
    configs = load_scoped_configs(
        config_path,
        include_project=not getattr(args, "no_project", False),
        report=not (
            getattr(args, "output_json", False) or getattr(args, "output_ndjson", False)
        ),
        terms=args.repo_patterns or (),
        groups=args.groups,
        narrow=functools.partial(
            narrow_repos, groups=args.groups, workspace_root=args.workspace_root
        ),
    )
    repo_paths = {pathlib.Path(repo["path"]).resolve() for repo in configs}
    found_repos, unmatched = select_repos(
        configs,
        args.repo_patterns or (),
        groups=args.groups,
        workspace_root=args.workspace_root,
    )
    explain_selection(
        configs,
        unmatched,
        Colors(get_color_mode(args.color), sys.stderr),
        groups=args.groups,
        workspace_root=args.workspace_root,
        config_path=config_path,
        include_project=not getattr(args, "no_project", False),
    )

    check_entry_homes(
        [repo for repo in found_repos if repo.get("worktrees")],
        config_path,
        worktrees=True,
        include_project=not getattr(args, "no_project", False),
    )

    output_mode = get_output_mode(args.output_json, args.output_ndjson)
    formatter = OutputFormatter(output_mode)
    colors = Colors(get_color_mode(args.color))
    # Keep only repos with worktrees configured. `prune` also takes the others,
    # because orphaned worktrees can outlive their configuration.
    prune = args.worktree_action == "prune"
    considered = [
        repo
        for repo in found_repos
        if repo.get("worktrees") or (prune and "skip_reason" not in repo)
    ]
    found_repos = drop_skipped(considered, formatter, colors)
    if (considered or unmatched) and not found_repos:
        formatter.finalize()
        return

    succeeded = True
    if args.worktree_action == "list":
        _handle_list(found_repos, formatter, colors)
    elif args.worktree_action == "sync":
        record_real_paths(found_repos)
        from .sync import _exit_on_sigint, _resolve_repo_timeout

        cancel_event = CancelFlag()
        # A preview changes nothing, so that Ctrl-C may end it anywhere.
        defer = contextlib.nullcontext if args.dry_run else defer_sigint
        try:
            with defer(cancel_event):
                succeeded = _handle_sync(
                    found_repos,
                    formatter,
                    colors,
                    dry_run=args.dry_run,
                    allow_discard=args.yes,
                    timeout=_resolve_repo_timeout(getattr(args, "timeout", None)),
                    cancel_event=cancel_event,
                )
            interrupted = cancel_event.is_set()
        except KeyboardInterrupt:
            interrupted = True
        if interrupted:
            formatter.finalize()
            write_stderr("Interrupted by user.\n")
            _exit_on_sigint()
    elif prune:
        succeeded = _handle_prune(
            found_repos,
            formatter,
            colors,
            dry_run=args.dry_run,
            yes=args.yes,
            repo_paths=repo_paths,
        )

    formatter.finalize()
    if not succeeded:
        raise SystemExit(1)


def _handle_list(
    repos: list[ConfigDict],
    formatter: OutputFormatter,
    colors: Colors,
) -> None:
    """Handle the worktree list subcommand.

    Parameters
    ----------
    repos : list[ConfigDict]
        List of repository configurations with worktrees.
    formatter : OutputFormatter
        Output formatter for JSON/NDJSON/human output.
    colors : Colors
        Color manager for terminal output.

    Notes
    -----
    See tests/test_worktree.py for integration tests.
    """
    if not repos:
        formatter.emit_text(
            colors.warning("No repositories with worktrees configured.")
        )
        return

    for repo, entries in plan_worktrees(repos):
        _emit_repo_header(repo, formatter, colors)
        for entry in entries:
            _emit_worktree_entry(entry, repo, formatter, colors)


def plan_worktrees(
    repos: list[ConfigDict], *, timeout: float = DEFAULT_STATUS_TIMEOUT
) -> list[tuple[ConfigDict, list[WorktreePlanEntry]]]:
    """Plan the worktrees of *repos*, which must have some.

    A repository that does not answer within *timeout* seconds, or can't be read, gets
    entries that say so.
    """

    def root(repo: ConfigDict) -> pathlib.Path:
        return expand_dir(pathlib.Path(str(repo.get("workspace_root", "."))))

    plans = map_in_threads(
        lambda repo: plan_worktree_sync(
            pathlib.Path(repo["path"]),
            repo.get("worktrees") or [],
            root(repo),
            repo_config=repo,
        ),
        repos,
        limit=DEFAULT_STATUS_CONCURRENCY,
        timeout=timeout,
        on_result=lambda entries: None,
        on_failure=lambda repo, error: failed_worktree_plan(
            repo.get("worktrees") or [], root(repo), error
        ),
    )
    return list(zip(repos, plans, strict=True))


def _emit_repo_header(
    repo: ConfigDict, formatter: OutputFormatter, colors: Colors
) -> None:
    """Print the repository that the next worktree rows belong to."""
    label = repo_label(repo.get("name", "unknown"), repo.get("alias"))
    path = PrivatePath(str(repo.get("path", ".")))
    formatter.emit_text(f"\n{colors.highlight(label)} ({path})")


def repo_fields(repo: ConfigDict) -> dict[str, JsonValue]:
    """Return what every JSON object about a repository says of its entry.

    >>> repo_fields({"name": "x", "path": "/c/x", "workspace_root": "/c/"})
    {'name': 'x', 'alias': None, 'path': '/c/x', 'workspace_root': '/c/'}
    """
    return {
        "name": str(repo.get("name", "unknown")),
        "alias": repo.get("alias"),
        "path": str(PrivatePath(str(repo.get("path", "unknown")))),
        "workspace_root": str(repo.get("workspace_root", "")),
    }


def _emit_worktree_entry(
    entry: WorktreePlanEntry,
    repo: ConfigDict,
    formatter: OutputFormatter,
    colors: Colors,
) -> None:
    """Emit a single worktree entry to both JSON and human output.

    Parameters
    ----------
    entry : WorktreePlanEntry
        The worktree plan entry to emit.
    repo : ConfigDict
        The entry of the repository that the worktree belongs to.
    formatter : OutputFormatter
        Output formatter for JSON/NDJSON/human output.
    colors : Colors
        Color manager for terminal output.

    Examples
    --------
    >>> from vcspull._internal.worktree_sync import WorktreeAction, WorktreePlanEntry
    >>> from vcspull.cli._colors import ColorMode, Colors
    >>> from vcspull.cli._output import OutputFormatter, OutputMode
    >>> entry = WorktreePlanEntry(
    ...     worktree_path=tmp_path / "wt",
    ...     ref_type="tag",
    ...     ref_value="v1.0.0",
    ...     action=WorktreeAction.CREATE,
    ... )
    >>> fmt = OutputFormatter(OutputMode.HUMAN)
    >>> repo = {"name": "flask", "path": tmp_path / "flask"}
    >>> _emit_worktree_entry(entry, repo, fmt, Colors(ColorMode.NEVER))
      + tag:v1.0.0           ... (missing)
    """
    symbol = WORKTREE_SYMBOLS.get(entry.action, "?")

    color_fn: t.Callable[[str], str]
    if entry.action == WorktreeAction.CREATE:
        color_fn = colors.success
    elif entry.action == WorktreeAction.UPDATE:
        color_fn = colors.warning
    elif entry.action == WorktreeAction.UNCHANGED:
        color_fn = colors.muted
    elif entry.action == WorktreeAction.BLOCKED:
        color_fn = colors.warning
    else:
        color_fn = colors.error

    ref_display = f"{entry.ref_type}:{entry.ref_value}"
    status = (
        "unknown" if entry.exists is None else "exists" if entry.exists else "missing"
    )

    # JSON output
    formatter.emit(
        {
            "reason": "worktree",
            **repo_fields(repo),
            "worktree_path": str(PrivatePath(entry.worktree_path)),
            "ref_type": entry.ref_type,
            "ref_value": entry.ref_value,
            "action": entry.action.value,
            "exists": entry.exists,
            "is_dirty": entry.is_dirty,
            "detail": entry.detail,
            "error": entry.error,
            "position": dataclasses.asdict(entry.position) if entry.position else None,
            "target_position": dataclasses.asdict(entry.target_position)
            if entry.target_position
            else None,
            "drifted": entry.drifted,
            **({"status": entry.status} if entry.status is not None else {}),
            **(
                {"left_commits": [commit for commit, _ in entry.left_commits]}
                if entry.left_commits
                else {}
            ),
            **(
                {
                    "retained_recoveries": [
                        sync_result_data(result) for result in entry.retained_recoveries
                    ]
                }
                if entry.retained_recoveries
                else {}
            ),
            **(sync_result_data(entry.result) if entry.result is not None else {}),
        }
    )

    # Human output
    detail_text = hide_private(entry.detail or entry.error or status)
    if entry.left_commits:
        detail_text += f"; {left_commits_text(entry.left_commits)}"
    formatter.emit_text(
        f"  {color_fn(symbol)} {colors.info(ref_display.ljust(20))} "
        f"{colors.muted(str(PrivatePath(entry.worktree_path)))} "
        f"({color_fn(detail_text)})"
    )

    for line in format_recovery_lines(entry.result, entry.retained_recoveries):
        formatter.emit_text(line)


def _handle_sync(
    repos: list[ConfigDict],
    formatter: OutputFormatter,
    colors: Colors,
    *,
    dry_run: bool = False,
    allow_discard: bool = False,
    timeout: float | None = None,
    cancel_event: CancelFlag | None = None,
) -> bool:
    """Handle the worktree sync subcommand.

    Parameters
    ----------
    repos : list[ConfigDict]
        List of repository configurations with worktrees.
    formatter : OutputFormatter
        Output formatter for JSON/NDJSON/human output.
    colors : Colors
        Color manager for terminal output.
    dry_run : bool
        If True, only preview what would be synced.
    cancel_event : CancelFlag | None
        Set by Ctrl-C; the sync stops after the current repository's results.

    Notes
    -----
    See tests/test_worktree.py for integration tests.
    """
    if not repos:
        formatter.emit_text(
            colors.warning("No repositories with worktrees configured.")
        )
        return True

    total_created = 0
    total_updated = 0
    total_unchanged = 0
    total_blocked = 0
    total_errors = 0
    login_hints: set[str] = set()

    plans = (
        plan_worktrees(repos, timeout=timeout or DEFAULT_STATUS_TIMEOUT)
        if dry_run
        else []
    )
    for index, repo in enumerate(repos):
        _emit_repo_header(repo, formatter, colors)

        interrupted = False
        try:
            if dry_run:
                result = WorktreeSyncResult()
                for entry in plans[index][1]:
                    result.add(entry)
            else:
                result = sync_all_worktrees(
                    pathlib.Path(str(repo.get("path", "."))),
                    repo.get("worktrees") or [],
                    expand_dir(pathlib.Path(str(repo.get("workspace_root", ".")))),
                    allow_discard=allow_discard,
                    repo_config=repo,
                    timeout=timeout,
                    cancel_event=cancel_event,
                )
        except WorktreeInterrupted as error:
            result = error.result
            interrupted = True
        except exc.VCSPullError as error:
            total_errors += 1
            formatter.emit(
                {
                    "reason": "worktree",
                    **repo_fields(repo),
                    "status": "error",
                    "error": str(error),
                }
            )
            if formatter.mode == OutputMode.HUMAN:
                errors = Colors(colors.mode, sys.stderr)
                write_stderr(f"{errors.error(str(error))}\n")
            continue

        for entry in result.entries:
            _emit_worktree_entry(entry, repo, formatter, colors)
            if hint := login_hint(entry.error or ""):
                login_hints.add(hint)

        total_created += result.created
        total_updated += result.updated
        total_unchanged += result.unchanged
        total_blocked += result.blocked
        total_errors += result.errors
        if interrupted or (cancel_event is not None and cancel_event.is_set()):
            raise KeyboardInterrupt

    # Summary
    action_word = "Would sync" if dry_run else "Synced"
    formatter.emit_text(
        f"\n{colors.info('Summary:')} {action_word} worktrees: "
        f"{colors.success(f'+{total_created}')} created, "
        f"{colors.warning(f'~{total_updated}')} updated, "
        f"{colors.muted(f'✓{total_unchanged}')} unchanged, "
        f"{colors.warning(f'⚠{total_blocked}')} blocked, "
        f"{colors.error(f'✗{total_errors}')} errors"
    )
    for hint in sorted(login_hints):
        formatter.emit_text(f"{colors.info('→')} {hint}")

    if dry_run:
        formatter.emit_text(
            colors.muted("Tip: run without --dry-run to apply changes.")
        )

    return True if dry_run else not (total_blocked or total_errors)


def _handle_prune(
    repos: list[ConfigDict],
    formatter: OutputFormatter,
    colors: Colors,
    *,
    dry_run: bool = False,
    yes: bool = False,
    repo_paths: collections.abc.Set[pathlib.Path] = frozenset(),
) -> bool:
    """Handle the worktree prune subcommand.

    Parameters
    ----------
    repos : list[ConfigDict]
        List of repository configurations with worktrees.
    formatter : OutputFormatter
        Output formatter for JSON/NDJSON/human output.
    colors : Colors
        Color manager for terminal output.
    dry_run : bool
        If True, only preview what would be pruned.
    yes : bool
        If True, remove without asking.
    repo_paths : collections.abc.Set[pathlib.Path]
        Where the config has repositories of their own. A linked worktree there
        is not an orphan.

    Returns
    -------
    bool
        False if a worktree was kept or could not be removed.

    Notes
    -----
    See tests/test_worktree.py for integration tests.
    """
    if not repos:
        formatter.emit_text(
            colors.warning("No repositories with worktrees configured.")
        )
        return True

    def emit(
        repo: ConfigDict, path: pathlib.Path, problem: str | None, *, error: bool
    ) -> None:
        shown = colors.muted(str(PrivatePath(path)))
        event = {
            "reason": "worktree",
            **repo_fields(repo),
            "worktree_path": str(PrivatePath(path)),
            "dry_run": dry_run,
        }
        if problem is None:
            formatter.emit({"action": "prune", **event})
            formatter.emit_text(
                f"  {colors.warning('-')} {'Would prune' if dry_run else 'Pruned'}: "
                f"{shown}"
            )
            return
        problem = hide_private(problem)
        formatter.emit(
            {"action": "error", **event, "error": problem}
            if error
            else {"action": "blocked", **event, "detail": problem}
        )
        symbol = colors.error("✗ Not pruned:") if error else colors.warning("⚠ Kept:")
        formatter.emit_text(f"  {symbol} {shown} ({problem})")

    orphans: list[tuple[ConfigDict, pathlib.Path]] = []
    kept = 0
    for repo in repos:
        repo_path = pathlib.Path(str(repo.get("path", ".")))
        named = [
            *(repo.get("worktrees") or []),
            *(
                WorktreeConfigDict(dir=str(path))
                for path in repo.get("skipped_worktrees", [])
            ),
        ]
        root = expand_dir(pathlib.Path(str(repo.get("workspace_root", "."))))
        found = [
            path
            for path in find_orphaned_worktrees(repo_path, named, root)
            if path not in repo_paths
        ]
        if not found:
            continue
        label = repo_label(repo.get("name", "unknown"), repo.get("alias"))
        formatter.emit_text(f"\n{colors.highlight(label)} ({PrivatePath(repo_path)})")
        for path in found:
            if problem := reason_to_keep_worktree(repo_path, path):
                kept += 1
                emit(repo, path, problem, error=False)
                continue
            orphans.append((repo, path))
            if dry_run:
                emit(repo, path, None, error=False)
            elif not yes:
                formatter.emit_text(
                    f"  {colors.warning('-')} {colors.muted(str(PrivatePath(path)))}"
                )

    if not orphans and not kept:
        formatter.emit_text(colors.muted("No orphaned worktrees to prune."))
        return True
    if dry_run:
        _emit_prune_summary(formatter, colors, "Would prune", len(orphans), kept, 0)
        if orphans:
            formatter.emit_text(
                colors.muted("Tip: run without --dry-run to apply changes.")
            )
        return True

    if orphans and not yes:
        count = _count_worktrees(len(orphans))
        if formatter.mode != OutputMode.HUMAN:
            msg = f"{count} to prune; use --yes to remove them, or --dry-run to list"
            raise exc.VCSPullError(msg)
        try:
            answer = ask(f"\n{colors.info(f'Remove {count}? [y/N]: ')}")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in {"y", "yes"}:
            formatter.emit_text(f"{colors.error('✗')} Nothing removed.")
            return True

    failed = 0
    for repo, path in orphans:
        try:
            remove_worktree(pathlib.Path(repo["path"]), path)
        except exc.WorktreeError as error:
            failed += 1
            emit(repo, path, str(error), error=True)
        else:
            emit(repo, path, None, error=False)
    pruned = len(orphans) - failed
    _emit_prune_summary(formatter, colors, "Pruned", pruned, kept, failed)
    return not (kept or failed)


def _count_worktrees(count: int) -> str:
    """Return a number of worktrees in words.

    >>> _count_worktrees(1), _count_worktrees(2)
    ('1 worktree', '2 worktrees')
    """
    return "1 worktree" if count == 1 else f"{count} worktrees"


def _emit_prune_summary(
    formatter: OutputFormatter,
    colors: Colors,
    action: str,
    pruned: int,
    kept: int,
    failed: int,
) -> None:
    """Print the counts, leaving out what did not happen.

    >>> from vcspull.cli._colors import ColorMode
    >>> formatter = OutputFormatter(OutputMode.HUMAN)
    >>> _emit_prune_summary(formatter, Colors(ColorMode.NEVER), "Pruned", 2, 0, 1)
    <BLANKLINE>
    Summary: Pruned 2 worktrees, 1 failed
    """
    parts = [f"{action} {_count_worktrees(pruned)}"]
    if kept:
        parts.append(colors.warning(f"{kept} kept"))
    if failed:
        parts.append(colors.error(f"{failed} failed"))
    formatter.emit_text(f"\n{colors.info('Summary:')} {', '.join(parts)}")
    if kept:
        tip = (
            "Tip: 'git worktree remove --force --force PATH', run in the repository, "
            "removes a kept worktree with its local work."
        )
        formatter.emit_text(colors.muted(tip))
