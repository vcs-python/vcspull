"""Worktree management CLI for vcspull."""

from __future__ import annotations

import argparse
import dataclasses
import pathlib
import typing as t

from vcspull import exc
from vcspull._internal.private_path import PrivatePath
from vcspull._internal.sync import format_recovery_lines, sync_result_data
from vcspull._internal.sync_process import CancelFlag, defer_sigint
from vcspull._internal.worktree_sync import (
    WorktreeAction,
    WorktreeInterrupted,
    WorktreePlanEntry,
    list_existing_worktrees,
    plan_worktree_sync,
    prune_worktrees,
    sync_all_worktrees,
)
from vcspull.config import (
    check_entry_homes,
    expand_dir,
    filter_by_group,
    filter_repos,
    load_scoped_configs,
    unique_repos,
)
from vcspull.types import WorktreeConfigDict
from vcspull.util import write_stderr

from ._colors import Colors, get_color_mode
from ._output import OutputFormatter, get_output_mode, repo_label
from ._workspaces import add_group_argument, drop_skipped, filter_by_workspace

if t.TYPE_CHECKING:
    from vcspull.types import ConfigDict


WORKTREE_SYMBOLS: dict[WorktreeAction, str] = {
    WorktreeAction.CREATE: "+",
    WorktreeAction.UPDATE: "~",
    WorktreeAction.UNCHANGED: "✓",
    WorktreeAction.BLOCKED: "⚠",
    WorktreeAction.ERROR: "✗",
}


def create_worktree_subparser(parser: argparse.ArgumentParser) -> None:
    """Create ``vcspull worktree`` argument subparser.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        The parser to configure
    """
    from .sync import _DEFAULT_REPO_TIMEOUT_SECONDS, _positive_int_arg

    subparsers = parser.add_subparsers(dest="worktree_action")

    # List subcommand
    list_parser = subparsers.add_parser(
        "list",
        help="list configured worktrees and their status",
    )
    _add_common_args(list_parser)

    # Sync subcommand
    sync_parser = subparsers.add_parser(
        "sync",
        help="create or update worktrees",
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
        action="store_true",
        help="authorize configured dirty: discard policies",
    )

    # Prune subcommand
    prune_parser = subparsers.add_parser(
        "prune",
        help="remove worktrees not in configuration",
    )
    _add_common_args(prune_parser)
    prune_parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="preview what would be pruned without making changes",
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
        help=(
            "terms: names or aliases of repos; accepts globs / fnmatch(3). "
            "A term that names an alias selects every repo that answers to it"
        ),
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
    )
    configs = filter_by_group(configs, args.groups)

    # Filter by patterns
    if args.repo_patterns:
        found_repos: list[ConfigDict] = []
        for pattern in args.repo_patterns:
            found_repos.extend(filter_repos(configs, name=pattern))

        # Deduplicate repos matched by multiple patterns
        found_repos = unique_repos(found_repos)
    else:
        found_repos = configs

    # Filter by workspace root
    if args.workspace_root:
        found_repos = filter_by_workspace(found_repos, args.workspace_root)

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
    if considered and not found_repos:
        formatter.finalize()
        return

    succeeded = True
    if args.worktree_action == "list":
        _handle_list(found_repos, formatter, colors)
    elif args.worktree_action == "sync":
        from .sync import _exit_on_sigint, _resolve_repo_timeout

        cancel_event = CancelFlag()
        try:
            with defer_sigint(cancel_event):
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
        _handle_prune(
            found_repos,
            formatter,
            colors,
            dry_run=args.dry_run,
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

    for repo in repos:
        repo_name = repo.get("name", "unknown")
        repo_path = pathlib.Path(str(repo.get("path", ".")))
        workspace_root = str(repo.get("workspace_root", "."))
        worktrees_config = repo.get("worktrees", [])

        if not worktrees_config:
            continue

        workspace_path = expand_dir(pathlib.Path(workspace_root))
        entries = plan_worktree_sync(
            repo_path, worktrees_config, workspace_path, repo_config=repo
        )

        # Human output: repo header
        formatter.emit_text(
            f"\n{colors.highlight(repo_label(repo_name, repo.get('alias')))} "
            f"({PrivatePath(repo_path)})"
        )

        for entry in entries:
            _emit_worktree_entry(entry, formatter, colors)


def _emit_worktree_entry(
    entry: WorktreePlanEntry,
    formatter: OutputFormatter,
    colors: Colors,
) -> None:
    """Emit a single worktree entry to both JSON and human output.

    Parameters
    ----------
    entry : WorktreePlanEntry
        The worktree plan entry to emit.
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
    >>> _emit_worktree_entry(entry, fmt, Colors(ColorMode.NEVER))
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
    detail_text = entry.detail or entry.error or status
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

    for repo in repos:
        repo_name = repo.get("name", "unknown")
        repo_path = pathlib.Path(str(repo.get("path", ".")))
        workspace_root = str(repo.get("workspace_root", "."))
        worktrees_config = repo.get("worktrees", [])

        if not worktrees_config:
            continue

        workspace_path = expand_dir(pathlib.Path(workspace_root))

        formatter.emit_text(
            f"\n{colors.highlight(repo_label(repo_name, repo.get('alias')))} "
            f"({PrivatePath(repo_path)})"
        )

        interrupted = False
        try:
            result = sync_all_worktrees(
                repo_path,
                worktrees_config,
                workspace_path,
                dry_run=dry_run,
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
                    "status": "error",
                    "name": repo_name,
                    "alias": repo.get("alias"),
                    "error": str(error),
                }
            )
            formatter.emit_text(colors.error(str(error)))
            continue

        for entry in result.entries:
            _emit_worktree_entry(entry, formatter, colors)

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
) -> None:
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

    Notes
    -----
    See tests/test_worktree.py for integration tests.
    """
    if not repos:
        formatter.emit_text(
            colors.warning("No repositories with worktrees configured.")
        )
        return

    total_pruned = 0

    for repo in repos:
        repo_name = repo.get("name", "unknown")
        repo_path = pathlib.Path(str(repo.get("path", ".")))
        workspace_root = str(repo.get("workspace_root", "."))
        worktrees_config = [
            *(repo.get("worktrees") or []),
            *(
                WorktreeConfigDict(dir=str(path))
                for path in repo.get("skipped_worktrees", [])
            ),
        ]

        workspace_path = expand_dir(pathlib.Path(workspace_root))

        # Get existing worktrees
        existing = list_existing_worktrees(repo_path)
        if not existing:
            continue

        pruned = prune_worktrees(
            repo_path,
            worktrees_config,
            workspace_path,
            dry_run=dry_run,
        )

        if pruned:
            formatter.emit_text(
                f"\n{colors.highlight(repo_label(repo_name, repo.get('alias')))} "
                f"({PrivatePath(repo_path)})"
            )
            for wt_path in pruned:
                action_word = "Would prune" if dry_run else "Pruned"
                formatter.emit_text(
                    f"  {colors.warning('-')} {action_word}: "
                    f"{colors.muted(str(PrivatePath(wt_path)))}"
                )
                formatter.emit(
                    {
                        "action": "prune",
                        "worktree_path": str(PrivatePath(wt_path)),
                        "dry_run": dry_run,
                    }
                )
                total_pruned += 1

    if total_pruned == 0:
        formatter.emit_text(colors.muted("No orphaned worktrees to prune."))
    else:
        action_word = "Would prune" if dry_run else "Pruned"
        formatter.emit_text(
            f"\n{colors.info('Summary:')} {action_word} {total_pruned} worktree(s)"
        )

    if dry_run and total_pruned > 0:
        formatter.emit_text(
            colors.muted("Tip: run without --dry-run to apply changes.")
        )
