"""Discover repositories from filesystem for vcspull."""

from __future__ import annotations

import argparse
import enum
import logging
import os
import pathlib
import subprocess
import traceback
import typing as t

from colorama import Fore, Style

from vcspull._internal import preview
from vcspull._internal.config_reader import DuplicateAwareConfigReader
from vcspull._internal.private_path import PrivatePath
from vcspull._internal.scopes import classify_scope
from vcspull.config import (
    _check_project_write_target,
    active_scope_files,
    build_repo_entry,
    canonicalize_workspace_path,
    check_alias_conflict,
    check_workspace_roots,
    expand_dir,
    find_home_config_files,
    find_raw_entry_at_checkout,
    get_pin_reason,
    is_pinned_for_op,
    known_entries_for_writer,
    merge_duplicate_workspace_roots,
    normalize_config_file_path,
    normalize_workspace_roots,
    project_handle_warning,
    resolve_clone_depth,
    save_config,
    save_config_yaml_with_items,
    warn_repeated_keys,
    workspace_root_label,
)
from vcspull.exc import VCSPullError

from ._output import ask

log = logging.getLogger(__name__)


class DiscoverAction(enum.Enum):
    """Action resolved for each discovered repo during ``vcspull discover``."""

    ADD = "add"
    SKIP_EXISTING = "skip_existing"
    SKIP_PINNED = "skip_pinned"


class _FoundRepo(t.NamedTuple):
    """A git checkout found while scanning, with its resolved clone depth.

    Attributes
    ----------
    name : str
        Repository name, which becomes the config key.
    url : str
        Remote URL to record for the repository.
    workspace_path : pathlib.Path
        Workspace root the entry is recorded under.
    shallow : bool
        Whether to record ``git.depth: 1``.
    depth : int | None
        Clone depth to record as ``git.depth``, or ``None`` for none.
    """

    name: str
    url: str
    workspace_path: pathlib.Path
    shallow: bool
    depth: int | None


def _classify_discover_action(existing_entry: t.Any) -> DiscoverAction:
    """Classify the discover action for a single repository.

    Parameters
    ----------
    existing_entry : Any
        Current config entry, or ``None`` if not yet in config.

    Examples
    --------
    Not in config — always add:

    >>> _classify_discover_action(None)
    <DiscoverAction.ADD: 'add'>

    Already in config:

    >>> _classify_discover_action({"repo": "git+ssh://x"})
    <DiscoverAction.SKIP_EXISTING: 'skip_existing'>

    Pinned for discover:

    >>> entry = {"repo": "git+ssh://x", "options": {"pin": {"discover": True}}}
    >>> _classify_discover_action(entry)
    <DiscoverAction.SKIP_PINNED: 'skip_pinned'>
    """
    if existing_entry is None:
        return DiscoverAction.ADD
    if is_pinned_for_op(existing_entry, "discover"):
        return DiscoverAction.SKIP_PINNED
    return DiscoverAction.SKIP_EXISTING


def is_git_worktree(path: pathlib.Path) -> bool:
    """Check if a directory is a git worktree (not a main repository).

    Git worktrees have a `.git` file (not directory) that points to
    the main repository's git directory.

    Parameters
    ----------
    path : pathlib.Path
        Path to check

    Returns
    -------
    bool
        True if the path is a git worktree, False otherwise

    Examples
    --------
    >>> import tempfile
    >>> import pathlib
    >>> with tempfile.TemporaryDirectory() as tmp:
    ...     tmp_path = pathlib.Path(tmp)
    ...     # A directory with no .git is not a worktree
    ...     is_git_worktree(tmp_path)
    False
    """
    git_path = path / ".git"

    # Worktrees have a .git file, not a directory
    if git_path.is_file():
        try:
            content = git_path.read_text().strip()
            # Worktrees point to .git/worktrees/, submodules point to .git/modules/
            # Both have "gitdir:" prefix, but only worktrees have "/worktrees/" in path
            return content.startswith("gitdir:") and "/worktrees/" in content
        except (OSError, PermissionError):
            return False

    return False


def get_git_origin_url(repo_path: pathlib.Path) -> str | None:
    """Get the origin URL from a git repository.

    Parameters
    ----------
    repo_path : pathlib.Path
        Path to the git repository

    Returns
    -------
    str | None
        The origin URL if found, None otherwise
    """
    try:
        result = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        log.debug("Could not get origin URL for %s: %s", repo_path, e)
        return None
    else:
        url = result.stdout.strip()
        return f"git+{url}" if url.startswith("file://") else url


def create_discover_subparser(parser: argparse.ArgumentParser) -> None:
    """Create ``vcspull discover`` argument subparser.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        The parser to configure
    """
    parser.add_argument(
        "scan_dir",
        metavar="PATH",
        nargs="?",
        default=None,
        help="Directory to scan for git repositories",
    )
    parser.add_argument(
        "-f",
        "--file",
        dest="config",
        metavar="FILE",
        help=(
            "path to config file to write "
            "(default: ~/.vcspull.yaml, else ./.vcspull.yaml)"
        ),
    )
    parser.add_argument(
        "-w",
        "--workspace",
        "--workspace-root",
        dest="workspace_root_path",
        metavar="DIR",
        help=(
            "Workspace root directory in config (e.g., '~/projects/'). "
            "If not specified, uses the directory that holds each repo. "
            "Applies the workspace root to all discovered repos."
        ),
    )
    parser.add_argument(
        "--pin",
        dest="pin",
        metavar="REF",
        help=(
            "Record a fixed commit, tag, or branch as the 'rev' for every "
            "discovered repository"
        ),
    )
    parser.add_argument(
        "--shallow",
        dest="shallow",
        action="store_true",
        help=(
            "Record 'git.depth: 1' for discovered repositories. "
            "Shallow checkouts are detected automatically; this forces it on "
            "for all."
        ),
    )
    parser.add_argument(
        "--depth",
        dest="depth",
        type=int,
        metavar="N",
        help=(
            "Record 'git.depth: N' for every discovered repository "
            "(clone --depth N on sync). Overrides --shallow."
        ),
    )
    parser.add_argument(
        "--recursive",
        "-r",
        action="store_true",
        help="Scan directories recursively",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help="Skip confirmation prompt",
    )
    parser.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Preview changes without writing to config file",
    )
    parser.add_argument(
        "--no-merge",
        dest="merge_duplicates",
        action="store_false",
        help="Skip merging duplicate workspace roots before writing",
    )
    parser.add_argument(
        "--include-worktrees",
        action="store_true",
        dest="include_worktrees",
        help="include git worktrees in discovery (excluded by default)",
    )
    parser.set_defaults(merge_duplicates=True)


def _resolve_workspace_path(
    workspace_root: str | None,
    repo_path_str: str | None,
    *,
    cwd: pathlib.Path,
) -> pathlib.Path:
    """Resolve workspace path from arguments.

    Parameters
    ----------
    workspace_root : str | None
        Workspace root path from user
    repo_path_str : str | None
        Repo path from user
    cwd : pathlib.Path
        Current working directory

    Returns
    -------
    pathlib.Path
        Resolved workspace path
    """
    if workspace_root:
        return canonicalize_workspace_path(workspace_root, cwd=cwd)
    if repo_path_str:
        return expand_dir(pathlib.Path(repo_path_str), cwd)
    return cwd


def _add_to_last_section(
    sections: list[tuple[str, object]],
    label: str,
    name: str,
    entry: object,
) -> None:
    """Add *entry* to the last section named *label*, or to a new one.

    Examples
    --------
    >>> sections = [("~/c/", {"a": "u"}), ("~/c/", {"b": "v"})]
    >>> _add_to_last_section(sections, "~/c/", "c", "w")
    >>> _add_to_last_section(sections, "~/d/", "d", "x")
    >>> sections
    [('~/c/', {'a': 'u'}), ('~/c/', {'b': 'v', 'c': 'w'}), ('~/d/', {'d': 'x'})]
    """
    for section_label, section in reversed(sections):
        if section_label == label and isinstance(section, dict):
            section[name] = entry
            return
    sections.append((label, {name: entry}))


def discover_repos(
    scan_dir_str: str,
    config_file_path_str: str | None,
    recursive: bool,
    workspace_root_override: str | None,
    yes: bool,
    dry_run: bool,
    *,
    merge_duplicates: bool = True,
    include_worktrees: bool = False,
    rev: str | None = None,
    shallow: bool = False,
    depth: int | None = None,
    include_project: bool = True,
) -> None:
    """Scan filesystem for git repositories and add to vcspull config.

    Parameters
    ----------
    scan_dir_str : str
        Directory to scan for git repositories
    config_file_path_str : str | None
        Path to config file, or None to use default
    recursive : bool
        Whether to scan subdirectories recursively
    workspace_root_override : str | None
        Workspace root to use in config (overrides automatic detection)
    yes : bool
        Whether to skip confirmation prompt
    dry_run : bool
        If True, preview changes without writing
    rev : str | None
        Commit, tag, or branch to record as ``working_copy.rev`` for every
        discovered repository.
    shallow : bool
        If ``True``, force ``git.depth: 1`` for every discovered
        repository; otherwise clone depth is auto-detected per repository.
    depth : int | None
        If set, record ``git.depth: N`` for every discovered repository;
        overrides ``shallow``.
    include_project : bool
        Whether project configs count when checking for handle collisions.
    """
    if depth is not None and depth < 1:
        log.error("--depth must be a positive integer (got %s)", depth)
        return

    scan_dir = expand_dir(pathlib.Path(scan_dir_str))
    cwd = pathlib.Path.cwd()
    home = pathlib.Path.home()
    target_workspace = (
        _resolve_workspace_path(workspace_root_override, None, cwd=cwd)
        if workspace_root_override
        else scan_dir
    )

    config_file_path: pathlib.Path
    if config_file_path_str:
        config_file_path = normalize_config_file_path(
            pathlib.Path(config_file_path_str)
        )
    else:
        home_configs = find_home_config_files(filetype=["yaml"])
        if not home_configs:
            config_file_path = cwd / ".vcspull.yaml"
            log.info(
                "%si%s No config specified and no default "
                "home config, will use/create %s%s%s",
                Fore.CYAN,
                Style.RESET_ALL,
                Fore.BLUE,
                PrivatePath(config_file_path),
                Style.RESET_ALL,
            )
        elif len(home_configs) > 1:
            log.error(
                "Multiple home_config files found, please specify one with -f/--file",
            )
            return
        else:
            config_file_path = home_configs[0]

    display_config_path = str(PrivatePath(config_file_path))
    allow_relative_workspace = (
        classify_scope(config_file_path, cwd=cwd, home=home) == "project"
    )
    explicit_target = bool(config_file_path_str)
    _check_project_write_target(
        config_file_path,
        [target_workspace],
        cwd=cwd,
        explicit=explicit_target,
    )

    raw_config: dict[str, object]
    duplicate_root_occurrences: dict[str, list[object]]
    top_level_items: list[tuple[str, object]] = []
    if config_file_path.exists() and config_file_path.is_file():
        try:
            (
                raw_config,
                duplicate_root_occurrences,
                top_level_items,
            ) = DuplicateAwareConfigReader.load_with_duplicates(config_file_path)
        except TypeError:
            log.exception(
                "Config file %s is not a valid YAML dictionary.",
                display_config_path,
            )
            return
        except Exception:
            log.exception(
                "Error loading YAML from %s. Aborting.",
                PrivatePath(config_file_path),
            )
            if log.isEnabledFor(logging.DEBUG):
                traceback.print_exc()
            return
        if raw_config is None:
            raw_config = {}
        elif not isinstance(raw_config, dict):
            log.error(
                "Config file %s is not a valid YAML dictionary.",
                display_config_path,
            )
            return
        warn_repeated_keys(config_file_path)
        check_workspace_roots(config_file_path, raw_config, cwd=cwd)
    else:
        raw_config = {}
        duplicate_root_occurrences = {}
        log.info(
            "%si%s Config file %s%s%s not found. A new one will be created.",
            Fore.CYAN,
            Style.RESET_ALL,
            Fore.BLUE,
            display_config_path,
            Style.RESET_ALL,
        )

    duplicate_merge_conflicts: list[str] = []
    duplicate_merge_changes = 0
    duplicate_merge_details: list[tuple[str, int]] = []
    # --no-merge writes every section that shares a workspace root back.
    repeated_sections: list[tuple[str, object]] = []

    if merge_duplicates:
        (
            raw_config,
            duplicate_merge_conflicts,
            duplicate_merge_changes,
            duplicate_merge_details,
        ) = merge_duplicate_workspace_roots(raw_config, duplicate_root_occurrences)
        for message in duplicate_merge_conflicts:
            log.warning(message)
        if duplicate_merge_changes and duplicate_merge_details:
            for label, occurrence_count in duplicate_merge_details:
                log.info(
                    "%s•%s Merged %s%d%s duplicate entr%s for workspace root %s%s%s",
                    Fore.BLUE,
                    Style.RESET_ALL,
                    Fore.YELLOW,
                    occurrence_count,
                    Style.RESET_ALL,
                    "y" if occurrence_count == 1 else "ies",
                    Fore.MAGENTA,
                    label,
                    Style.RESET_ALL,
                )
    elif duplicate_root_occurrences:
        repeated_sections = top_level_items
        raw_config, *_ = merge_duplicate_workspace_roots(
            raw_config, duplicate_root_occurrences
        )
        duplicate_merge_details = [
            (label, len(values)) for label, values in duplicate_root_occurrences.items()
        ]
        for label, occurrence_count in duplicate_merge_details:
            log.warning(
                "%s•%s Duplicate workspace root %s%s%s appears %s%d%s time%s; "
                "skipping merge because --no-merge was provided.",
                Fore.BLUE,
                Style.RESET_ALL,
                Fore.MAGENTA,
                label,
                Style.RESET_ALL,
                Fore.YELLOW,
                occurrence_count,
                Style.RESET_ALL,
                "" if occurrence_count == 1 else "s",
            )

    explicit_relative_override = workspace_root_override in {".", "./"}
    preserve_cwd_label = explicit_relative_override or allow_relative_workspace

    if merge_duplicates:
        (
            raw_config,
            workspace_map,
            merge_conflicts,
            merge_changes,
        ) = normalize_workspace_roots(
            raw_config,
            cwd=cwd,
            home=home,
            preserve_cwd_label=preserve_cwd_label,
        )
    else:
        (
            _,
            workspace_map,
            merge_conflicts,
            merge_changes,
        ) = normalize_workspace_roots(
            raw_config,
            cwd=cwd,
            home=home,
            preserve_cwd_label=preserve_cwd_label,
        )

    for message in merge_conflicts:
        log.warning(message)

    found_repos: list[_FoundRepo] = []

    override_workspace_path: pathlib.Path | None = None
    if workspace_root_override:
        override_workspace_path = _resolve_workspace_path(
            workspace_root_override,
            None,
            cwd=cwd,
        )

    # TODO(#discover-non-git): Also scan for .hg and .svn repositories
    if recursive:
        for root, dirs, files in os.walk(scan_dir):
            # Check for .git as directory (regular repos) or file (worktrees)
            git_path = pathlib.Path(root) / ".git"
            if ".git" in dirs or (".git" in files and git_path.is_file()):
                repo_path = pathlib.Path(root)

                # Skip worktrees unless explicitly included
                if not include_worktrees and is_git_worktree(repo_path):
                    log.debug(
                        "Skipping git worktree at %s",
                        PrivatePath(repo_path),
                    )
                    continue

                repo_name = repo_path.name
                repo_url = get_git_origin_url(repo_path)

                if not repo_url:
                    log.warning(
                        "Could not determine remote URL for git repository "
                        "at %s. Skipping.",
                        PrivatePath(repo_path),
                    )
                    continue

                workspace_path = override_workspace_path or repo_path.parent
                repo_shallow, repo_depth = resolve_clone_depth(
                    repo_path,
                    explicit_shallow=shallow,
                    explicit_depth=depth,
                )
                found_repos.append(
                    _FoundRepo(
                        repo_name,
                        repo_url,
                        workspace_path,
                        repo_shallow,
                        repo_depth,
                    ),
                )
    else:
        for item in scan_dir.iterdir():
            git_path = item / ".git"
            if item.is_dir() and (git_path.is_dir() or git_path.is_file()):
                # Skip worktrees unless explicitly included
                if not include_worktrees and is_git_worktree(item):
                    log.debug(
                        "Skipping git worktree at %s",
                        PrivatePath(item),
                    )
                    continue

                repo_name = item.name
                repo_url = get_git_origin_url(item)

                if not repo_url:
                    log.warning(
                        "Could not determine remote URL for git repository "
                        "at %s. Skipping.",
                        PrivatePath(item),
                    )
                    continue

                workspace_path = override_workspace_path or scan_dir
                repo_shallow, repo_depth = resolve_clone_depth(
                    item,
                    explicit_shallow=shallow,
                    explicit_depth=depth,
                )
                found_repos.append(
                    _FoundRepo(
                        repo_name,
                        repo_url,
                        workspace_path,
                        repo_shallow,
                        repo_depth,
                    ),
                )

    if not found_repos:
        log.info(
            "%s!%s No git repositories found in %s%s%s. Nothing to import.",
            Fore.YELLOW,
            Style.RESET_ALL,
            Fore.BLUE,
            PrivatePath(scan_dir),
            Style.RESET_ALL,
        )
        return

    _check_project_write_target(
        config_file_path,
        [r.workspace_path / r.name for r in found_repos],
        cwd=cwd,
        explicit=explicit_target,
    )

    repos_to_add: list[_FoundRepo] = []
    existing_repos: list[_FoundRepo] = []

    known = known_entries_for_writer(
        cwd=cwd,
        include_project=include_project,
    )
    target_in_stack = not explicit_target or os.path.realpath(config_file_path) in {
        os.path.realpath(file)
        for file, _ in active_scope_files(cwd=cwd, include_project=include_project)
    }

    for found in found_repos:
        name, url, workspace_path = found.name, found.url, found.workspace_path
        workspace_label = workspace_map.get(workspace_path)
        if workspace_label is None:
            workspace_label = workspace_root_label(
                workspace_path,
                cwd=cwd,
                home=home,
                preserve_cwd_label=preserve_cwd_label,
            )
            workspace_map[workspace_path] = workspace_label

        checkout_dir = pathlib.Path(os.path.normpath(workspace_path / name))
        target_section = raw_config.get(workspace_label, {})
        existing_entry: object = (
            target_section.get(name) if isinstance(target_section, dict) else None
        )
        if existing_entry is None:
            located_raw = find_raw_entry_at_checkout(
                raw_config, checkout_dir, cwd=cwd, file=config_file_path
            )
            if located_raw is not None:
                existing_entry = located_raw[2]
        if (
            existing_entry is None
            and target_in_stack
            and any(
                entry.where == checkout_dir and entry.alias is not None
                for entry in known
            )
        ):
            existing_entry = {"repo": url}
        discover_action = _classify_discover_action(existing_entry)
        if discover_action in {
            DiscoverAction.SKIP_EXISTING,
            DiscoverAction.SKIP_PINNED,
        }:
            if discover_action == DiscoverAction.SKIP_PINNED:
                reason = get_pin_reason(existing_entry)
                log.debug(
                    "Skipping pinned repo '%s'%s",
                    name,
                    f" ({reason})" if reason else "",
                )
            existing_repos.append(found)
        elif conflict := check_alias_conflict(
            raw_config,
            name,
            known=known,
            identity=workspace_path / name,
            target=config_file_path,
            cwd=cwd,
            explicit=explicit_target,
        ):
            log.warning(
                "%s!%s Skipping '%s': %s. Rename or remove that alias to add it.",
                Fore.YELLOW,
                Style.RESET_ALL,
                name,
                conflict,
            )
        else:
            if project_warning := project_handle_warning(
                known,
                name,
                identity=workspace_path / name,
                target=config_file_path,
            ):
                log.warning("Adding '%s': %s", name, project_warning)
            repos_to_add.append(found)

    if existing_repos:
        # Show summary only when there are many existing repos
        if len(existing_repos) > 5:
            log.info(
                "%s!%s Found %s%d%s existing repositories already in configuration.",
                Fore.YELLOW,
                Style.RESET_ALL,
                Fore.CYAN,
                len(existing_repos),
                Style.RESET_ALL,
            )
        else:
            # Show details only for small numbers
            log.info(
                "%s!%s Found %s%d%s existing repositories in configuration:",
                Fore.YELLOW,
                Style.RESET_ALL,
                Fore.CYAN,
                len(existing_repos),
                Style.RESET_ALL,
            )
            for name, url, workspace_path, _shallow, _depth in existing_repos:
                workspace_label = workspace_map.get(workspace_path)
                if workspace_label is None:
                    workspace_label = workspace_root_label(
                        workspace_path,
                        cwd=cwd,
                        home=home,
                        preserve_cwd_label=preserve_cwd_label,
                    )
                    workspace_map[workspace_path] = workspace_label
                    raw_config.setdefault(workspace_label, {})
                log.info(
                    "  %s•%s %s%s%s (%s%s%s) at %s%s%s%s in %s%s%s",
                    Fore.BLUE,
                    Style.RESET_ALL,
                    Fore.CYAN,
                    name,
                    Style.RESET_ALL,
                    Fore.YELLOW,
                    url,
                    Style.RESET_ALL,
                    Fore.MAGENTA,
                    workspace_label,
                    name,
                    Style.RESET_ALL,
                    Fore.BLUE,
                    display_config_path,
                    Style.RESET_ALL,
                )

    changes_made = merge_duplicates and (
        merge_changes > 0 or duplicate_merge_changes > 0
    )

    if not repos_to_add:
        if existing_repos:
            log.info(
                "%s✓%s All found repositories already exist in the configuration. "
                "%sNothing to do.%s",
                Fore.GREEN,
                Style.RESET_ALL,
                Fore.GREEN,
                Style.RESET_ALL,
            )
        if changes_made and not dry_run:
            try:
                save_config(config_file_path, raw_config)
                log.info(
                    "%s✓%s Successfully updated %s%s%s.",
                    Fore.GREEN,
                    Style.RESET_ALL,
                    Fore.BLUE,
                    display_config_path,
                    Style.RESET_ALL,
                )
            except Exception:
                log.exception(
                    "Error saving config to %s",
                    PrivatePath(config_file_path),
                )
                if log.isEnabledFor(logging.DEBUG):
                    traceback.print_exc()
            return
        return

    # Show what will be added
    log.info(
        "\n%sFound %d new %s to %s:%s",
        Fore.GREEN,
        len(repos_to_add),
        "repository" if len(repos_to_add) == 1 else "repositories",
        "preview" if dry_run else "import",
        Style.RESET_ALL,
    )
    shown_to_add, remaining_to_add = preview.slice_preview(
        repos_to_add,
        preview.LIST_PREVIEW_LIMIT,
    )
    for (
        repo_name,
        repo_url,
        _determined_base_key,
        repo_shallow,
        repo_depth,
    ) in shown_to_add:
        log.info(
            "  %s+%s %s%s%s (%s%s%s)",
            Fore.GREEN,
            Style.RESET_ALL,
            Fore.CYAN,
            repo_name,
            Style.RESET_ALL,
            Fore.YELLOW,
            repo_url,
            Style.RESET_ALL,
        )
        if rev:
            log.info(
                "    %s•%s rev: %s%s%s",
                Fore.BLUE,
                Style.RESET_ALL,
                Fore.YELLOW,
                rev,
                Style.RESET_ALL,
            )
        if repo_depth is not None:
            log.info(
                "    %s•%s depth: %s%s%s",
                Fore.BLUE,
                Style.RESET_ALL,
                Fore.YELLOW,
                repo_depth,
                Style.RESET_ALL,
            )
        elif repo_shallow:
            log.info(
                "    %s•%s shallow: %strue%s",
                Fore.BLUE,
                Style.RESET_ALL,
                Fore.YELLOW,
                Style.RESET_ALL,
            )
    if remaining_to_add > 0:
        log.info(
            "  %s…%s and %s%d%s more %s",
            Fore.BLUE,
            Style.RESET_ALL,
            Fore.YELLOW,
            remaining_to_add,
            Style.RESET_ALL,
            "repository" if remaining_to_add == 1 else "repositories",
        )

    if dry_run:
        log.info(
            "\n%s→%s Dry run complete. No changes made to %s%s%s.",
            Fore.YELLOW,
            Style.RESET_ALL,
            Fore.BLUE,
            display_config_path,
            Style.RESET_ALL,
        )
        return

    if not yes:
        try:
            confirm = ask(
                f"\n{Fore.CYAN}Import these repositories? [y/N]: {Style.RESET_ALL}",
            ).lower()
        except EOFError:
            confirm = ""
        if confirm not in {"y", "yes"}:
            log.info("%s✗%s Aborted by user.", Fore.RED, Style.RESET_ALL)
            return

    imported_count = 0
    for repo_name, repo_url, workspace_path, repo_shallow, repo_depth in repos_to_add:
        workspace_label = workspace_map.get(workspace_path)
        if workspace_label is None:
            workspace_label = workspace_root_label(
                workspace_path,
                cwd=cwd,
                home=home,
                preserve_cwd_label=preserve_cwd_label,
            )
            workspace_map[workspace_path] = workspace_label

        section = raw_config.get(workspace_label)
        if section is None:
            section = {}
            raw_config[workspace_label] = section
        elif not isinstance(section, dict):
            log.warning(
                "Workspace root '%s' in config is not a dictionary. Skipping repo %s.",
                workspace_label,
                repo_name,
            )
            continue

        workspace_section = t.cast("dict[str, object]", raw_config[workspace_label])
        if repo_name not in workspace_section:
            try:
                new_entry = build_repo_entry(
                    repo_url,
                    rev=rev,
                    shallow=repo_shallow,
                    depth=repo_depth,
                )
            except VCSPullError as error:
                log.error("%s: %s", repo_name, error)  # noqa: TRY400
                return
            workspace_section[repo_name] = new_entry
            if repeated_sections:
                _add_to_last_section(
                    repeated_sections, workspace_label, repo_name, new_entry
                )
            imported_count += 1
            if imported_count <= preview.LIST_PREVIEW_LIMIT:
                log.info(
                    "%s+%s Importing %s'%s'%s (%s%s%s) under '%s%s%s'.",
                    Fore.GREEN,
                    Style.RESET_ALL,
                    Fore.CYAN,
                    repo_name,
                    Style.RESET_ALL,
                    Fore.YELLOW,
                    repo_url,
                    Style.RESET_ALL,
                    Fore.MAGENTA,
                    workspace_label,
                    Style.RESET_ALL,
                )
            changes_made = True

    remaining_imported = imported_count - preview.LIST_PREVIEW_LIMIT
    if remaining_imported > 0:
        log.info(
            "  %s…%s and %s%d%s more %s",
            Fore.BLUE,
            Style.RESET_ALL,
            Fore.YELLOW,
            remaining_imported,
            Style.RESET_ALL,
            "repository" if remaining_imported == 1 else "repositories",
        )

    if changes_made:
        try:
            if repeated_sections:
                save_config_yaml_with_items(config_file_path, repeated_sections)
            else:
                save_config(config_file_path, raw_config)
            log.info(
                "%s✓%s Successfully updated %s%s%s.",
                Fore.GREEN,
                Style.RESET_ALL,
                Fore.BLUE,
                display_config_path,
                Style.RESET_ALL,
            )
        except Exception:
            log.exception(
                "Error saving config to %s",
                PrivatePath(config_file_path),
            )
            if log.isEnabledFor(logging.DEBUG):
                traceback.print_exc()
            return
    else:
        log.info(
            "%s✓%s No changes made to the configuration.",
            Fore.GREEN,
            Style.RESET_ALL,
        )
