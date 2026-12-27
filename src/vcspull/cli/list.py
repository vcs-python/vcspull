"""List repositories functionality for vcspull."""

from __future__ import annotations

import argparse
import logging
import pathlib

from vcspull._internal.private_path import PrivatePath
from vcspull.config import (
    GroupNames,
    filter_by_group,
    filter_repos,
    load_scoped_configs,
    unique_repos,
)
from vcspull.types import ConfigDict

from ._colors import Colors, get_color_mode
from ._output import OutputFormatter, get_output_mode, repo_label, skip_note
from ._workspaces import add_group_argument, filter_by_workspace

log = logging.getLogger(__name__)


def create_list_subparser(parser: argparse.ArgumentParser) -> None:
    """Create ``vcspull list`` argument subparser.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        The parser to configure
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
            "terms: a name or an alias (supports fnmatch). "
            "A term that names an alias selects every repo that answers to it"
        ),
    )
    parser.add_argument(
        "--tree",
        action="store_true",
        help="display repositories grouped by workspace root",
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
    parser.add_argument(
        "--include-worktrees",
        action="store_true",
        dest="include_worktrees",
        help="include configured worktrees in the listing",
    )


def list_repos(
    repo_patterns: list[str],
    config_path: pathlib.Path | None,
    workspace_root: str | None,
    tree: bool,
    output_json: bool,
    output_ndjson: bool,
    color: str,
    include_worktrees: bool = False,
    include_project: bool = True,
    groups: GroupNames = (),
) -> None:
    """List configured repositories.

    Parameters
    ----------
    repo_patterns : list[str]
        Patterns to filter repositories (fnmatch)
    config_path : pathlib.Path | None
        Path to config file, or None to auto-discover
    workspace_root : str | None
        Filter by workspace root
    tree : bool
        Group by workspace root in tree view
    output_json : bool
        Output as JSON
    output_ndjson : bool
        Output as NDJSON
    color : str
        Color mode (auto, always, never)
    include_worktrees : bool
        Include configured worktrees in the listing (default: False)
    include_project : bool
        Include ``.vcspull.*`` files found above the working directory
    groups : GroupNames
        Only repositories in at least one of these groups
    """
    # Load configs
    configs = load_scoped_configs(
        config_path,
        include_project=include_project,
        report=not (output_json or output_ndjson),
        terms=repo_patterns or (),
        groups=groups,
    )
    configs = filter_by_group(configs, groups)

    # Filter by patterns if provided
    if repo_patterns:
        found_repos: list[ConfigDict] = []
        for pattern in repo_patterns:
            found_repos.extend(filter_repos(configs, name=pattern))
        found_repos = unique_repos(found_repos)
    else:
        # No patterns = all repos
        found_repos = configs

    # Further filter by workspace root if specified
    if workspace_root:
        found_repos = filter_by_workspace(found_repos, workspace_root)

    # Initialize output formatter and colors
    output_mode = get_output_mode(output_json, output_ndjson)
    formatter = OutputFormatter(output_mode)
    colors = Colors(get_color_mode(color))

    if not found_repos:
        formatter.emit_text(colors.warning("No repositories found."))
        formatter.finalize()
        return

    # Output based on mode
    if tree:
        _output_tree(found_repos, formatter, colors, include_worktrees)
    else:
        _output_flat(found_repos, formatter, colors, include_worktrees)

    formatter.finalize()


def _output_flat(
    repos: list[ConfigDict],
    formatter: OutputFormatter,
    colors: Colors,
    include_worktrees: bool = False,
) -> None:
    """Output repositories in flat list format.

    Parameters
    ----------
    repos : list[ConfigDict]
        Repositories to display
    formatter : OutputFormatter
        Output formatter
    colors : Colors
        Color manager
    include_worktrees : bool
        Whether to include configured worktrees
    """
    for repo in repos:
        repo_name = repo.get("name", "unknown")
        repo_url = repo.get("url", repo.get("pip_url", "unknown"))
        repo_path = repo.get("path", "unknown")

        # JSON/NDJSON output (contract home for privacy/portability)
        formatter.emit(
            {
                "name": repo_name,
                "alias": repo.get("alias"),
                "url": str(repo_url),
                "path": str(PrivatePath(repo_path)),
                "workspace_root": str(repo.get("workspace_root", "")),
                # A new list, because `list[str]` is not a `list[JsonValue]`.
                "groups": list(repo.get("groups", [])),
                "skip_reason": repo.get("skip_reason"),
            },
        )

        # Human output (contract home directory for privacy/brevity)
        formatter.emit_text(
            f"{colors.muted('•')} "
            f"{colors.info(repo_label(repo_name, repo.get('alias')))} "
            f"{colors.muted('→')} {PrivatePath(repo_path)}"
            f"{colors.muted(skip_note(repo.get('skip_reason')))}",
        )

        # Output worktrees if enabled
        worktrees = repo.get("worktrees")
        if include_worktrees and worktrees:
            for wt in worktrees:
                wt_dir = wt.get("dir", "unknown")
                ref_type = (
                    "tag"
                    if wt.get("tag")
                    else "branch"
                    if wt.get("branch")
                    else "commit"
                )
                ref_value = wt.get("tag") or wt.get("branch") or wt.get("commit")

                formatter.emit(
                    {
                        "type": "worktree",
                        "parent_repo": repo_name,
                        "dir": wt_dir,
                        "ref_type": ref_type,
                        "ref_value": ref_value,
                    }
                )

                formatter.emit_text(
                    f"    {colors.muted('└─')} {colors.warning(ref_type)}:"
                    f"{colors.info(str(ref_value))} "
                    f"{colors.muted('→')} {wt_dir}",
                )


def _output_tree(
    repos: list[ConfigDict],
    formatter: OutputFormatter,
    colors: Colors,
    include_worktrees: bool = False,
) -> None:
    """Output repositories grouped by workspace root (tree view).

    Parameters
    ----------
    repos : list[ConfigDict]
        Repositories to display
    formatter : OutputFormatter
        Output formatter
    colors : Colors
        Color manager
    include_worktrees : bool
        Whether to include configured worktrees
    """
    # Group by workspace root
    by_workspace: dict[str, list[ConfigDict]] = {}
    for repo in repos:
        workspace = str(repo.get("workspace_root", "unknown"))
        by_workspace.setdefault(workspace, []).append(repo)

    # Output grouped
    for workspace in sorted(by_workspace.keys()):
        workspace_repos = by_workspace[workspace]

        # Human output: workspace header
        formatter.emit_text(f"\n{colors.highlight(workspace)}")

        for repo in workspace_repos:
            repo_name = repo.get("name", "unknown")
            repo_url = repo.get("url", repo.get("pip_url", "unknown"))
            repo_path = repo.get("path", "unknown")

            # JSON/NDJSON output (contract home for privacy/portability)
            formatter.emit(
                {
                    "name": repo_name,
                    "alias": repo.get("alias"),
                    "url": str(repo_url),
                    "path": str(PrivatePath(repo_path)),
                    "workspace_root": workspace,
                    # A new list, because `list[str]` is not a `list[JsonValue]`.
                    "groups": list(repo.get("groups", [])),
                    "skip_reason": repo.get("skip_reason"),
                },
            )

            # Human output: indented repo (contract home directory for privacy/brevity)
            formatter.emit_text(
                f"  {colors.muted('•')} "
                f"{colors.info(repo_label(repo_name, repo.get('alias')))} "
                f"{colors.muted('→')} {PrivatePath(repo_path)}"
                f"{colors.muted(skip_note(repo.get('skip_reason')))}",
            )

            # Output worktrees if enabled
            worktrees_tree = repo.get("worktrees")
            if include_worktrees and worktrees_tree:
                for wt in worktrees_tree:
                    wt_dir = wt.get("dir", "unknown")
                    ref_type = (
                        "tag"
                        if wt.get("tag")
                        else "branch"
                        if wt.get("branch")
                        else "commit"
                    )
                    ref_value = wt.get("tag") or wt.get("branch") or wt.get("commit")

                    formatter.emit(
                        {
                            "type": "worktree",
                            "parent_repo": repo_name,
                            "dir": wt_dir,
                            "ref_type": ref_type,
                            "ref_value": ref_value,
                        }
                    )

                    formatter.emit_text(
                        f"      {colors.muted('└─')} {colors.warning(ref_type)}:"
                        f"{colors.info(str(ref_value))} "
                        f"{colors.muted('→')} {wt_dir}",
                    )
