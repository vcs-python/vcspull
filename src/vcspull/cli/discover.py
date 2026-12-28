"""Discover repositories from filesystem for vcspull."""

from __future__ import annotations

import argparse
import collections.abc as cabc
import enum
import logging
import os
import pathlib
import typing as t

from vcspull._internal import preview
from vcspull._internal.private_path import PrivatePath, shell_path
from vcspull._internal.scopes import classify_scope
from vcspull._internal.worktree_sync import is_git_worktree
from vcspull.config import (
    _check_project_write_target,
    build_repo_entry,
    canonicalize_workspace_path,
    check_alias_conflict,
    check_target_sections,
    check_workspace_roots,
    conditional_checkouts,
    expand_dir,
    find_default_config_file,
    find_raw_entry_at_checkout,
    get_pin_reason,
    in_active_stack,
    is_pinned_for_op,
    known_entries_for_writer,
    merge_duplicate_workspace_roots,
    normalize_config_file_path,
    normalize_workspace_roots,
    override_warning,
    project_handle_warning,
    read_config,
    resolve_clone_depth,
    root_entries,
    save_config,
    save_config_yaml_with_items,
    skipped_file_warning,
    warn_repeated_keys,
    workspace_root_label,
    writes_relative_roots,
    writing_config,
)
from vcspull.exc import VCSPullError
from vcspull.types import ConfigDict
from vcspull.validator import reserved_name_problem

from ._colors import Colors, get_color_mode
from ._output import ask
from .add import _entry_url, get_git_origin_url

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
    source : pathlib.Path
        Where the checkout was found.
    """

    name: str
    url: str
    workspace_path: pathlib.Path
    shallow: bool
    depth: int | None
    source: pathlib.Path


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


def _find_git_checkouts(
    scan_dir: pathlib.Path, *, recursive: bool
) -> cabc.Iterator[pathlib.Path]:
    """Yield the git checkouts in a directory, sorted by path.

    Examples
    --------
    >>> for name in ("b", "a", "group/c", "plain"):
    ...     (tmp_path / name).mkdir(parents=True)
    ...     if name != "plain":
    ...         (tmp_path / name / ".git").mkdir()
    >>> [path.name for path in _find_git_checkouts(tmp_path, recursive=False)]
    ['a', 'b']
    >>> [path.name for path in _find_git_checkouts(tmp_path, recursive=True)]
    ['a', 'b', 'c']
    """
    if not recursive:
        for path in sorted(scan_dir.iterdir()):
            if path.is_dir() and (path / ".git").exists():
                yield path
        return
    for root, directories, files in os.walk(scan_dir):
        directories.sort()
        if ".git" in directories or ".git" in files:
            yield pathlib.Path(root)


def create_discover_subparser(parser: argparse.ArgumentParser) -> None:
    """Create ``vcspull discover`` argument subparser.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        The parser to configure
    """
    from .sync import _positive_int_arg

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
            "(default: ~/.vcspull.yaml or .json, else ./.vcspull.yaml, else the "
            "one in ~/.config/vcspull/)"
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
        type=_positive_int_arg,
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
    parser.add_argument(
        "--color",
        choices=["auto", "always", "never"],
        default="auto",
        help="when to use colors (default: auto)",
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
    color: str = "auto",
) -> int:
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
    color : str
        Color output mode (``auto``, ``always``, or ``never``).

    Returns
    -------
    int
        Exit code (``0`` on success or interactive abort, ``1`` when
        confirmation is required on a non-TTY stdin).

    Examples
    --------
    >>> scan = tmp_path / "empty"
    >>> scan.mkdir()
    >>> discover_repos(
    ...     scan_dir_str=str(scan),
    ...     config_file_path_str=str(tmp_path / ".vcspull.yaml"),
    ...     recursive=False,
    ...     workspace_root_override=None,
    ...     yes=True,
    ...     dry_run=True,
    ...     color="never",
    ... )
    0
    """
    colors = Colors(get_color_mode(color))

    if depth is not None and depth < 1:
        log.error("--depth must be a positive integer (got %s)", depth)
        return 1

    scan_dir = expand_dir(pathlib.Path(scan_dir_str))
    if not scan_dir.is_dir():
        problem = "is not a directory" if scan_dir.exists() else "does not exist"
        log.error("%s %s.", PrivatePath(scan_dir), problem)
        return 1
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
        config_file_path = find_default_config_file(cwd) or cwd / ".vcspull.yaml"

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

    reader = read_config(config_file_path, missing_ok=True)
    raw_config: dict[str, object] = reader.content
    duplicate_root_occurrences = reader.duplicate_sections
    top_level_items = reader.top_level_items
    declared = top_level_items or list(raw_config.items())
    if config_file_path.exists():
        warn_repeated_keys(config_file_path)
        check_workspace_roots(config_file_path, declared, cwd=cwd)
    else:
        log.info(
            "%s Config file %s not found. A new one will be created.",
            colors.info("i"),
            colors.muted(display_config_path),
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
                    "%s Merged %s duplicate entr%s for workspace root %s",
                    colors.muted("•"),
                    colors.warning(str(occurrence_count)),
                    "y" if occurrence_count == 1 else "ies",
                    colors.highlight(label),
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
                "%s Duplicate workspace root %s appears %s time%s; "
                "skipping merge because --no-merge was provided.",
                colors.muted("•"),
                colors.highlight(label),
                colors.warning(str(occurrence_count)),
                "" if occurrence_count == 1 else "s",
            )

    explicit_relative_override = workspace_root_override in {
        ".",
        "./",
    } and writes_relative_roots(config_file_path, cwd=cwd)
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
    for repo_path in _find_git_checkouts(scan_dir, recursive=recursive):
        # Skip worktrees unless explicitly included
        if not include_worktrees and is_git_worktree(repo_path):
            log.debug("Skipping git worktree at %s", PrivatePath(repo_path))
            continue

        repo_url = get_git_origin_url(repo_path)
        if not repo_url:
            log.warning(
                "Could not determine remote URL for git repository at %s. Skipping.",
                PrivatePath(repo_path),
            )
            continue

        repo_shallow, repo_depth = resolve_clone_depth(
            repo_path,
            explicit_shallow=shallow,
            explicit_depth=depth,
        )
        found_repos.append(
            _FoundRepo(
                repo_path.name,
                repo_url,
                override_workspace_path or repo_path.parent,
                repo_shallow,
                repo_depth,
                repo_path,
            ),
        )

    if not found_repos and (scan_dir / ".git").exists():
        log.info(
            "%s %s is a repository itself. Add it with: vcspull add %s",
            colors.warning("!"),
            colors.muted(str(PrivatePath(scan_dir))),
            shell_path(scan_dir),
        )
        return 0

    if not found_repos:
        log.info(
            "%s No git repositories found in %s. Nothing to import.",
            colors.warning("!"),
            colors.muted(str(PrivatePath(scan_dir))),
        )
        return 0

    _check_project_write_target(
        config_file_path,
        [r.workspace_path / r.name for r in found_repos],
        cwd=cwd,
        explicit=explicit_target,
    )

    repos_to_add: list[_FoundRepo] = []
    existing_repos: list[tuple[_FoundRepo, pathlib.Path]] = []
    taken: dict[pathlib.Path, str] = {}

    expanded: dict[str, list[ConfigDict]] = {}
    known = known_entries_for_writer(
        cwd=cwd,
        include_project=include_project,
        expanded=expanded,
    )
    target_in_stack = not explicit_target or in_active_stack(
        config_file_path, cwd=cwd, include_project=include_project
    )
    conditional = conditional_checkouts(
        cwd=cwd, include_project=include_project, expanded=expanded
    )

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
        configured_in = config_file_path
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
        if existing_entry is None and target_in_stack:
            other_file = conditional.get(checkout_dir) or next(
                (
                    entry.file
                    for entry in known
                    if entry.where == checkout_dir
                    and (entry.alias is not None or entry.identity != checkout_dir)
                ),
                None,
            )
            if other_file is not None:
                existing_entry = {"repo": url}
                configured_in = other_file
        there = taken.get(checkout_dir)
        if there == url:
            continue
        if there is None and existing_entry is not None:
            there = url if found.source == checkout_dir else _entry_url(existing_entry)
        if there not in {None, url}:
            log.warning(
                "%s Skipping '%s' at %s (%s): %s is the place of another "
                "repository (%s). Add it under a name of its own with "
                "'vcspull add %s --name NAME'.",
                colors.warning("!"),
                name,
                PrivatePath(found.source),
                url,
                PrivatePath(checkout_dir),
                there,
                PrivatePath(found.source),
            )
            continue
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
            existing_repos.append((found, configured_in))
        elif problem := reserved_name_problem(name):
            log.warning(
                "%s Skipping '%s' at %s: %s. Add it under another one with "
                "'vcspull add %s --name NAME'.",
                colors.warning("!"),
                name,
                PrivatePath(found.source),
                problem,
                shell_path(found.source),
            )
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
                "%s Skipping '%s': %s. Rename or remove that alias to add it.",
                colors.warning("!"),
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
            if target_in_stack and (
                warning := override_warning(
                    known,
                    checkout_dir,
                    url,
                    target=config_file_path,
                    cwd=cwd,
                    include_project=include_project,
                )
            ):
                log.warning("%s %s", colors.warning("!"), warning)
            repos_to_add.append(found)
            taken[checkout_dir] = url

    check_target_sections(
        config_file_path,
        declared,
        {found.workspace_path for found in repos_to_add},
        cwd=cwd,
    )
    if repos_to_add and (warning := skipped_file_warning(config_file_path)):
        log.warning("%s", warning)

    if existing_repos:
        # Show summary only when there are many existing repos
        if len(existing_repos) > 5:
            log.info(
                "%s Found %s existing repositories already in configuration.",
                colors.warning("!"),
                colors.info(str(len(existing_repos))),
            )
        else:
            # Show details only for small numbers
            log.info(
                "%s Found %s existing %s in configuration:",
                colors.warning("!"),
                colors.info(str(len(existing_repos))),
                "repository" if len(existing_repos) == 1 else "repositories",
            )
            for found, file in existing_repos:
                name, workspace_path = found.name, found.workspace_path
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
                    "  %s %s (%s) at %s in %s",
                    colors.muted("•"),
                    colors.info(name),
                    colors.warning(found.url),
                    colors.highlight(f"{workspace_label}{name}"),
                    colors.muted(str(PrivatePath(file))),
                )

    changes_made = merge_duplicates and (
        merge_changes > 0 or duplicate_merge_changes > 0
    )

    if not repos_to_add:
        if existing_repos:
            log.info(
                "%s All found repositories already exist in the configuration. %s",
                colors.success("✓"),
                colors.success("Nothing to do."),
            )
        if changes_made and not dry_run:
            with writing_config(config_file_path):
                save_config(config_file_path, raw_config)
            log.info(
                "%s Successfully updated %s.",
                colors.success("✓"),
                colors.muted(display_config_path),
            )
        return 0

    # Show what will be added
    log.info(
        "\n%s",
        colors.success(
            f"Found {len(repos_to_add)} new "
            f"{'repository' if len(repos_to_add) == 1 else 'repositories'} "
            f"to {'preview' if dry_run else 'import'}:"
        ),
    )
    shown_to_add, remaining_to_add = preview.slice_preview(
        repos_to_add,
        preview.LIST_PREVIEW_LIMIT,
    )
    for (
        repo_name,
        repo_url,
        workspace_path,
        repo_shallow,
        repo_depth,
        _source,
    ) in shown_to_add:
        log.info(
            "  %s %s (%s) → %s",
            colors.success("+"),
            colors.info(repo_name),
            colors.warning(repo_url),
            colors.muted(str(PrivatePath(workspace_path / repo_name))),
        )
        if rev:
            log.info(
                "    %s rev: %s",
                colors.muted("•"),
                colors.warning(rev),
            )
        if repo_depth is not None:
            log.info(
                "    %s depth: %s",
                colors.muted("•"),
                colors.warning(str(repo_depth)),
            )
        elif repo_shallow:
            log.info(
                "    %s shallow: %s",
                colors.muted("•"),
                colors.warning("true"),
            )
    if remaining_to_add > 0:
        log.info(
            "  %s and %s more %s",
            colors.muted("…"),
            colors.warning(str(remaining_to_add)),
            "repository" if remaining_to_add == 1 else "repositories",
        )

    if dry_run:
        log.info(
            "\n%s Dry run complete. No changes made to %s.",
            colors.warning("→"),
            colors.muted(display_config_path),
        )
        return 0

    if not yes:
        try:
            confirm = ask(
                f"\n{colors.info('Import these repositories? [y/N]: ')}",
            ).lower()
        except EOFError:
            confirm = ""
        if confirm not in {"y", "yes"}:
            log.info("%s Aborted by user.", colors.error("✗"))
            return 0

    imported_count = 0
    for found in repos_to_add:
        repo_name, workspace_path = found.name, found.workspace_path
        workspace_label = workspace_map.get(workspace_path)
        if workspace_label is None:
            workspace_label = workspace_root_label(
                workspace_path,
                cwd=cwd,
                home=home,
                preserve_cwd_label=preserve_cwd_label,
            )
            workspace_map[workspace_path] = workspace_label

        workspace_section = root_entries(
            config_file_path, workspace_label, raw_config.get(workspace_label)
        )
        raw_config[workspace_label] = workspace_section
        if repo_name not in workspace_section:
            try:
                new_entry = build_repo_entry(
                    found.url,
                    rev=rev,
                    shallow=found.shallow,
                    depth=found.depth,
                )
            except VCSPullError as error:
                log.error("%s: %s", repo_name, error)  # noqa: TRY400
                return 1
            workspace_section[repo_name] = new_entry
            if repeated_sections:
                _add_to_last_section(
                    repeated_sections, workspace_label, repo_name, new_entry
                )
            imported_count += 1
            if imported_count <= preview.LIST_PREVIEW_LIMIT:
                log.info(
                    "%s Importing %s (%s) under '%s'.",
                    colors.success("+"),
                    colors.info(f"'{repo_name}'"),
                    colors.warning(found.url),
                    colors.highlight(workspace_label),
                )
            changes_made = True

    remaining_imported = imported_count - preview.LIST_PREVIEW_LIMIT
    if remaining_imported > 0:
        log.info(
            "  %s and %s more %s",
            colors.muted("…"),
            colors.warning(str(remaining_imported)),
            "repository" if remaining_imported == 1 else "repositories",
        )

    if changes_made:
        with writing_config(config_file_path):
            if repeated_sections:
                save_config_yaml_with_items(config_file_path, repeated_sections)
            else:
                save_config(config_file_path, raw_config)
        log.info(
            "%s Successfully updated %s.",
            colors.success("✓"),
            colors.muted(display_config_path),
        )
    else:
        log.info(
            "%s No changes made to the configuration.",
            colors.success("✓"),
        )
    return 0
