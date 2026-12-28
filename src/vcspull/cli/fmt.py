"""Format vcspull configuration files."""

from __future__ import annotations

import argparse
import collections.abc
import copy
import enum
import logging
import pathlib
import typing as t

from colorama import Fore, Style

from vcspull._internal import preview, scopes
from vcspull._internal.config_style import apply_config_style
from vcspull._internal.private_path import PrivatePath
from vcspull.config import (
    ScopeLabel,
    canonicalize_workspace_path,
    check_workspace_roots,
    detect_legacy_repo_options,
    duplicate_alias_drops,
    file_handle_notices,
    file_scope,
    find_default_config_file,
    is_pinned_for_op,
    merge_duplicate_workspace_roots,
    migrate_repo_entry,
    normalize_config_file_path,
    normalize_workspace_roots,
    project_config_contained,
    read_config,
    save_config_items,
    warn_repeated_keys,
    writing_config,
)
from vcspull.exc import VCSPullError
from vcspull.types import ConfigStyle

log = logging.getLogger(__name__)

RepoConfigData: t.TypeAlias = str | pathlib.Path | t.Mapping[str, object]


class FmtAction(enum.Enum):
    """Action resolved for each repo entry during ``vcspull fmt``."""

    NORMALIZE = "normalize"
    NO_CHANGE = "no_change"
    SKIP_PINNED = "skip_pinned"


def create_fmt_subparser(parser: argparse.ArgumentParser) -> None:
    """Create ``vcspull fmt`` argument subparser."""
    parser.add_argument(
        "-f",
        "--file",
        dest="config",
        metavar="FILE",
        help=(
            "path to config file "
            "(default: ~/.vcspull.yaml or .json, else ./.vcspull.yaml, else the "
            "one in ~/.config/vcspull/)"
        ),
    )
    parser.add_argument(
        "--write",
        "-w",
        action="store_true",
        help="Write formatted configuration back to file",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help=(
            "Format all discovered config files across system, user, and project scopes"
        ),
    )
    parser.add_argument(
        "--no-merge",
        dest="merge_roots",
        action="store_false",
        help="Do not merge duplicate workspace roots when formatting",
    )
    parser.add_argument(
        "--style",
        dest="style",
        choices=["concise", "standard", "verbose"],
        default=None,
        help="Convert repo entries to the given style (concise, standard, verbose)",
    )
    parser.set_defaults(merge_roots=True)


def normalize_repo_config(repo_data: RepoConfigData) -> dict[str, object]:
    """Normalize repository configuration to verbose format.

    Parameters
    ----------
    repo_data : str | pathlib.Path | Mapping[str, object]
        Repository configuration (string URL or dict)

    Returns
    -------
    dict
        Normalized repository configuration with 'repo' key

    Examples
    --------
    String entries are wrapped:

    >>> from vcspull.cli.fmt import normalize_repo_config
    >>> normalize_repo_config("git+https://example.com/r.git")
    {'repo': 'git+https://example.com/r.git'}

    Dict with ``url`` key is normalized to ``repo``:

    >>> normalize_repo_config({"url": "git+https://example.com/r.git"})
    {'repo': 'git+https://example.com/r.git'}

    Dict already using ``repo`` key passes through unchanged:

    >>> normalize_repo_config({"repo": "git+https://example.com/r.git"})
    {'repo': 'git+https://example.com/r.git'}

    When both ``url`` and ``repo`` keys are present, both are preserved
    (deduplication is left to the caller):

    >>> normalize_repo_config({"url": "git+https://example.com/u.git", "repo": "git+https://example.com/r.git"})
    {'url': 'git+https://example.com/u.git', 'repo': 'git+https://example.com/r.git'}
    """
    if isinstance(repo_data, str):
        # Convert compact format to verbose format
        return {"repo": repo_data}
    if isinstance(repo_data, pathlib.Path):
        return {"repo": str(repo_data)}
    _, normalized = migrate_repo_entry(dict(repo_data))
    if "url" in normalized and "repo" not in normalized:
        normalized = normalized.copy()
        normalized["repo"] = normalized.pop("url")
    return t.cast("dict[str, object]", normalized)


def _classify_fmt_action(repo_data: object) -> tuple[FmtAction, object]:
    """Classify the fmt action for a single repository entry.

    Returns the action and the (possibly normalized) data so that
    callers do not need to call :func:`normalize_repo_config` a second
    time.

    Parameters
    ----------
    repo_data : Any
        Repository configuration value (string, dict, or other).

    Returns
    -------
    tuple[FmtAction, Any]
        The resolved action and the resulting repo data.  For
        ``NORMALIZE`` the second element is the normalized dict; for
        ``NO_CHANGE`` and ``SKIP_PINNED`` it is the original *repo_data*.

    Examples
    --------
    String entries need normalization:

    >>> _classify_fmt_action("git+ssh://x")
    (<FmtAction.NORMALIZE: 'normalize'>, {'repo': 'git+ssh://x'})

    Dict with ``url`` key needs normalization:

    >>> _classify_fmt_action({"url": "git+ssh://x"})
    (<FmtAction.NORMALIZE: 'normalize'>, {'repo': 'git+ssh://x'})

    Already normalized dict:

    >>> _classify_fmt_action({"repo": "git+ssh://x"})
    (<FmtAction.NO_CHANGE: 'no_change'>, {'repo': 'git+ssh://x'})

    Pinned entry is preserved verbatim:

    >>> pinned = {"repo": "git+ssh://x", "options": {"pin": True}}
    >>> action, data = _classify_fmt_action(pinned)
    >>> action
    <FmtAction.SKIP_PINNED: 'skip_pinned'>
    >>> data == pinned
    True
    >>> entry = {"repo": "git+ssh://x", "options": {"pin": {"fmt": True}}}
    >>> _classify_fmt_action(entry)[0]
    <FmtAction.SKIP_PINNED: 'skip_pinned'>

    Pinned for import only — fmt still normalizes:

    >>> entry = {"url": "git+ssh://x", "options": {"pin": {"import": True}}}
    >>> action, data = _classify_fmt_action(entry)
    >>> action
    <FmtAction.NORMALIZE: 'normalize'>
    >>> data["repo"]
    'git+ssh://x'
    """
    if is_pinned_for_op(repo_data, "fmt"):
        return FmtAction.SKIP_PINNED, repo_data
    if not isinstance(repo_data, (str, pathlib.Path, collections.abc.Mapping)):
        return FmtAction.NO_CHANGE, repo_data
    normalized = normalize_repo_config(repo_data)
    if normalized != repo_data:
        return FmtAction.NORMALIZE, normalized
    return FmtAction.NO_CHANGE, repo_data


def _without_redundant_alias(repo_data: object, repo_name: str) -> object:
    """Return *repo_data* without an ``alias`` equal to its own entry name.

    Examples
    --------
    >>> _without_redundant_alias({"repo": "u", "alias": "docs"}, "docs")
    {'repo': 'u'}
    >>> _without_redundant_alias({"repo": "u", "alias": "x", "name": "x"}, "docs")
    {'repo': 'u', 'name': 'x'}
    >>> _without_redundant_alias({"repo": "u", "alias": "x"}, "docs")
    {'repo': 'u', 'alias': 'x'}
    """
    if not isinstance(repo_data, dict) or "alias" not in repo_data:
        return repo_data
    alias = repo_data.get("alias")
    raw_name = repo_data.get("name")
    name = raw_name if isinstance(raw_name, str) and raw_name else repo_name
    if not isinstance(alias, str) or alias != name:
        return repo_data
    return {key: value for key, value in repo_data.items() if key != "alias"}


def _dropped_alias_note(occurrences: collections.abc.Sequence[object]) -> str:
    """Format a parenthetical note for aliases dropped when merging duplicates.

    Examples
    --------
    >>> _dropped_alias_note(
    ...     [{"docs": {"repo": "u"}}, {"docs": {"repo": "u", "alias": "y"}}]
    ... )
    " (alias 'y' on the later definition of 'docs' will be dropped)"
    >>> _dropped_alias_note([{"docs": "u"}, {"docs": "u"}])
    ''
    """
    first: dict[str, object] = {}
    for section in occurrences:
        if isinstance(section, dict):
            for key, value in section.items():
                if isinstance(key, str):
                    first.setdefault(key, value)
    notes = [
        f"alias '{dropped['alias']}' on the "
        f"{'earlier' if dropped is first.get(key) else 'later'} definition of "
        f"'{key}' will be dropped"
        for key, _kept, dropped in duplicate_alias_drops(occurrences)
    ]
    return f" ({'; '.join(notes)})" if notes else ""


def _redundant_aliases(
    config_data: t.Mapping[str, object],
    *,
    pinned: bool = False,
) -> list[tuple[str, str]]:
    """Return ``(name, alias)`` for redundant self-aliases in *config_data*.

    Examples
    --------
    >>> data = {
    ...     "~/w/": {
    ...         "docs": {"repo": "u", "alias": "docs"},
    ...         "x": {"repo": "u", "alias": "x", "options": {"pin": True}},
    ...     }
    ... }
    >>> _redundant_aliases(data)
    [('docs', 'docs')]
    >>> _redundant_aliases(data, pinned=True)
    [('x', 'x')]
    """
    found: list[tuple[str, str]] = []
    for repos in config_data.values():
        if not isinstance(repos, dict):
            continue
        for repo_name, repo_data in repos.items():
            if is_pinned_for_op(repo_data, "fmt") != pinned:
                continue
            if _without_redundant_alias(repo_data, repo_name) is not repo_data:
                assert isinstance(repo_data, dict)
                name = repo_data.get("name", repo_name)
                found.append((str(name), str(repo_data["alias"])))
    return found


def format_config(
    config_data: t.Mapping[str, object],
    style: ConfigStyle | None = None,
    *,
    base_dirs: collections.abc.Mapping[str, pathlib.Path] | None = None,
) -> tuple[dict[str, object], int]:
    """Format vcspull configuration for consistency.

    Parameters
    ----------
    config_data : dict
        Raw configuration data
    style : ConfigStyle | None
        When set, convert all repo entries to this style after sorting.
    base_dirs : Mapping[str, pathlib.Path] | None
        Mapping of workspace labels to resolved directories for reading local
        checkout remotes under :attr:`~vcspull.types.ConfigStyle.VERBOSE`.

    Returns
    -------
    tuple[dict, int]
        Formatted configuration and count of changes made
    """
    changes = 0
    formatted: dict[str, object] = {}
    pinned_keys: set[tuple[str, str]] = set()

    for directory in sorted(config_data.keys()):
        repos = config_data[directory]

        if not isinstance(repos, dict):
            formatted[directory] = repos
            continue

        repos_map = t.cast("dict[str, object]", repos)
        formatted_dir: dict[str, object] = {}

        for repo_name in sorted(repos_map.keys()):
            repo_data = repos_map[repo_name]
            try:
                action, result = _classify_fmt_action(repo_data)
            except (TypeError, ValueError) as error:
                msg = f"{directory!r} -> {repo_name!r} -> {error}"
                raise ValueError(msg) from error
            if action == FmtAction.SKIP_PINNED:
                pinned_keys.add((directory, repo_name))
                formatted_dir[repo_name] = copy.deepcopy(result)
            else:
                result = _without_redundant_alias(result, repo_name)
                if style is None and result != repo_data:
                    changes += 1
                formatted_dir[repo_name] = result

        if list(repos_map.keys()) != list(formatted_dir.keys()):
            changes += 1

        formatted[directory] = formatted_dir

    if list(config_data.keys()) != sorted(config_data.keys()):
        changes += 1

    if style is not None:
        unpinned = {
            directory: {
                repo_name: repo_val
                for repo_name, repo_val in repos.items()
                if (directory, repo_name) not in pinned_keys
                and isinstance(repo_val, (str, collections.abc.Mapping))
            }
            for directory, repos in formatted.items()
            if isinstance(repos, dict)
        }
        restyled, _style_changes, style_warnings = apply_config_style(
            unpinned,
            style=style,
            base_dirs=base_dirs,
        )
        for directory, repos in formatted.items():
            orig_dir = config_data[directory]
            if not isinstance(repos, dict) or not isinstance(
                orig_dir, collections.abc.Mapping
            ):
                continue
            restyled_dir = restyled[directory]
            assert isinstance(restyled_dir, dict)
            for repo_name in list(repos.keys()):
                if (
                    directory,
                    repo_name,
                ) in pinned_keys or repo_name not in restyled_dir:
                    continue
                repos[repo_name] = restyled_dir[repo_name]
                if repos[repo_name] != orig_dir[repo_name]:
                    changes += 1
        shown_warnings, remaining_warnings = preview.slice_preview(
            style_warnings,
            preview.LIST_PREVIEW_LIMIT,
        )
        for warning in shown_warnings:
            log.warning(
                "%s•%s %s",
                Fore.YELLOW,
                Style.RESET_ALL,
                warning,
            )
        if remaining_warnings > 0:
            log.warning(
                "  %s…%s and %s%d%s more %s",
                Fore.YELLOW,
                Style.RESET_ALL,
                Fore.YELLOW,
                remaining_warnings,
                Style.RESET_ALL,
                "entry" if remaining_warnings == 1 else "entries",
            )

    return formatted, changes


def _sorted_sections(
    sections: collections.abc.Sequence[tuple[str, object]],
    base_dirs: collections.abc.Mapping[str, pathlib.Path],
) -> list[tuple[str, object]]:
    """Sort *sections* by label, keeping those for one directory in file order.

    Examples
    --------
    >>> home = pathlib.Path("/home/ana/code")
    >>> sections = [("~/z/", 1), ("~/code/", 2), ("$HOME/code/", 3)]
    >>> base_dirs = {"~/code/": home, "$HOME/code/": home}
    >>> _sorted_sections(sections, base_dirs)
    [('~/code/', 2), ('$HOME/code/', 3), ('~/z/', 1)]
    """
    first: dict[object, str] = {}
    for label, _section in sections:
        first.setdefault(base_dirs.get(label, label), label)
    return sorted(
        sections, key=lambda section: first[base_dirs.get(section[0], section[0])]
    )


def format_sections(
    sections: collections.abc.Sequence[tuple[str, object]],
    style: ConfigStyle | None = None,
    *,
    base_dirs: collections.abc.Mapping[str, pathlib.Path] | None = None,
) -> tuple[list[tuple[str, object]], int]:
    """Format workspace sections one by one, keeping those that share a root.

    Parameters
    ----------
    sections : Sequence[tuple[str, object]]
        ``(workspace label, section)`` pairs in file order.
    style : ConfigStyle | None
        Passed to :func:`format_config`.
    base_dirs : Mapping[str, pathlib.Path] | None
        Passed to :func:`format_config`. Sections with the same directory keep
        their order, because the last definition of a repository is the one in use.

    Returns
    -------
    tuple[list[tuple[str, object]], int]
        Formatted sections sorted by label, and count of changes made.

    Examples
    --------
    >>> formatted, changes = format_sections(
    ...     [("~/c/", {"a": "u"}), ("~/c/", {"b": "v"})]
    ... )
    >>> formatted
    [('~/c/', {'a': {'repo': 'u'}}), ('~/c/', {'b': {'repo': 'v'}})]
    >>> changes
    2
    """
    formatted: list[tuple[str, object]] = []
    ordered = _sorted_sections(sections, base_dirs or {})
    changes = int([label for label, _ in sections] != [label for label, _ in ordered])
    for label, section in ordered:
        config, section_changes = format_config(
            {label: section}, style=style, base_dirs=base_dirs
        )
        formatted.append((label, config[label]))
        changes += section_changes
    return formatted, changes


def format_single_config(
    config_file_path: pathlib.Path,
    write: bool,
    *,
    merge_roots: bool,
    style: ConfigStyle | None = None,
    explicit: bool = True,
    scope: ScopeLabel | None = None,
) -> bool:
    """Format a single vcspull configuration file.

    Parameters
    ----------
    config_file_path : pathlib.Path
        Path to config file
    write : bool
        Whether to write changes back to file
    merge_roots : bool
        Merge duplicate workspace roots when True (default behavior)
    explicit : bool
        The caller named this file with ``--file``.
    scope : ScopeLabel, optional
        Pre-resolved scope label from ``--all`` discovery.

    Returns
    -------
    bool
        True if formatting was successful, False otherwise
    """
    # Precompute redacted path for CLI output.
    display_config_path = str(PrivatePath(config_file_path))

    if scope is None and not project_config_contained(
        config_file_path,
        explicit=explicit,
    ):
        return False

    # Load existing config
    try:
        reader = read_config(config_file_path)
    except VCSPullError as error:
        log.error("%s", error)  # noqa: TRY400
        return False
    raw_config = reader.content
    duplicate_root_occurrences = reader.duplicate_sections
    top_level_items = reader.top_level_items
    warn_repeated_keys(config_file_path)

    # Format the configuration
    cwd = pathlib.Path.cwd()
    home = pathlib.Path.home()
    try:
        check_workspace_roots(
            config_file_path, top_level_items or list(raw_config.items()), cwd=cwd
        )
    except VCSPullError as error:
        log.error("%s", error)  # noqa: TRY400
        return False

    duplicate_merge_conflicts: list[str] = []
    duplicate_merge_changes = 0
    duplicate_merge_details: list[tuple[str, int]] = []

    working_config = copy.deepcopy(raw_config)

    if merge_roots:
        (
            working_config,
            duplicate_merge_conflicts,
            duplicate_merge_changes,
            duplicate_merge_details,
        ) = merge_duplicate_workspace_roots(working_config, duplicate_root_occurrences)
    elif duplicate_root_occurrences:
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

    if merge_roots:
        # In any other file, ``./`` would move with the working directory.
        relative = scopes.classify_scope(
            config_file_path, cwd=cwd, home=home
        ) == "project" or not {".", "./"}.isdisjoint(working_config)
        normalization_result = normalize_workspace_roots(
            working_config,
            cwd=cwd,
            home=home,
            preserve_cwd_label=relative,
        )
        (
            normalized_config,
            workspace_map,
            merge_conflicts,
            normalization_changes,
        ) = normalization_result
        base_dirs = {label: path for path, label in workspace_map.items()}
    else:
        # What the file loads as; the sections themselves are formatted apart.
        normalized_config, *_ = merge_duplicate_workspace_roots(
            working_config, duplicate_root_occurrences
        )
        merge_conflicts = []
        normalization_changes = 0
        base_dirs = {
            label: canonicalize_workspace_path(label, cwd=cwd)
            for label in normalized_config
        }

    for message in merge_conflicts:
        log.warning(message)
    for message in duplicate_merge_conflicts:
        log.warning(message)

    # --no-merge keeps every section that shares a workspace root.
    repeated_sections = (
        top_level_items if duplicate_root_occurrences and not merge_roots else []
    )
    sections: list[tuple[str, object]] = repeated_sections or list(
        normalized_config.items()
    )
    try:
        formatted_sections, change_count = format_sections(
            sections,
            style=style,
            base_dirs=base_dirs,
        )
    except (ValueError, VCSPullError) as error:
        log.error("%s: %s", display_config_path, error)  # noqa: TRY400
        return False
    change_count += normalization_changes + duplicate_merge_changes

    shared = file_handle_notices(
        normalized_config,
        config_file_path,
        scope=scope or file_scope(config_file_path, explicit=explicit),
        cwd=cwd,
    )

    def report_notes() -> None:
        """Log in-file shared handles and pinned redundant aliases."""
        notes: list[str] = [
            line for notice in shared for line in notice.message_for().splitlines()
        ]
        notes.extend(
            f"Redundant alias '{alias}' on '{name}' stays: the entry is pinned, "
            "and a pin protects it from every writer, fmt --write included"
            for label, section in sections
            for name, alias in _redundant_aliases({label: section}, pinned=True)
        )
        if not notes:
            return
        log.info(
            "\n%sNotes%s (fmt changes nothing for these):", Fore.CYAN, Style.RESET_ALL
        )
        for line in notes:
            log.info("  %s", line)

    if change_count == 0:
        log.info(
            "%s✓%s %s%s%s is already formatted correctly.",
            Fore.GREEN,
            Style.RESET_ALL,
            Fore.BLUE,
            display_config_path,
            Style.RESET_ALL,
        )
        report_notes()
        return True

    # Show what would be changed
    log.info(
        "%si%s Found %s%d%s formatting %s in %s%s%s",
        Fore.CYAN,
        Style.RESET_ALL,
        Fore.YELLOW,
        change_count,
        Style.RESET_ALL,
        "issue" if change_count == 1 else "issues",
        Fore.BLUE,
        display_config_path,
        Style.RESET_ALL,
    )

    # Analyze and report specific changes
    if merge_roots and normalization_changes > 0:
        log.info(
            "  %s•%s Normalized workspace root labels",
            Fore.BLUE,
            Style.RESET_ALL,
        )

    if merge_roots and duplicate_merge_details:
        for label, occurrence_count in duplicate_merge_details:
            log.info(
                "  %s•%s Merged %s%d%s duplicate entr%s for workspace root %s%s%s%s",
                Fore.BLUE,
                Style.RESET_ALL,
                Fore.YELLOW,
                occurrence_count,
                Style.RESET_ALL,
                "y" if occurrence_count == 1 else "ies",
                Fore.MAGENTA,
                label,
                Style.RESET_ALL,
                _dropped_alias_note(duplicate_root_occurrences.get(label, [])),
            )

    redundant = [
        pair
        for label, section in sections
        for pair in _redundant_aliases({label: section})
    ]
    for name, alias in redundant:
        log.info(
            "  %s•%s Redundant alias '%s' on '%s' will be removed",
            Fore.BLUE,
            Style.RESET_ALL,
            alias,
            name,
        )

    compact_to_verbose = 0
    url_to_repo = 0

    for _label, repos in sections:
        if isinstance(repos, dict):
            for repo_data in repos.values():
                if style is not ConfigStyle.CONCISE and isinstance(repo_data, str):
                    compact_to_verbose += 1
                elif (
                    isinstance(repo_data, dict)
                    and "url" in repo_data
                    and "repo" not in repo_data
                    and not is_pinned_for_op(repo_data, "fmt")
                ):
                    url_to_repo += 1

    moved_options = sum(
        not is_pinned_for_op(section[name], "fmt")
        for label, section in sections
        if isinstance(section, dict)
        for _, name in detect_legacy_repo_options({label: section})
    )
    if moved_options > 0:
        log.info(
            "  %s•%s Options of %d %s move to 'working_copy', 'git', 'hg', or 'svn'",
            Fore.BLUE,
            Style.RESET_ALL,
            moved_options,
            "repository" if moved_options == 1 else "repositories",
        )

    if compact_to_verbose > 0:
        log.info(
            "  %s•%s %d %s from compact to verbose format",
            Fore.BLUE,
            Style.RESET_ALL,
            compact_to_verbose,
            "repository" if compact_to_verbose == 1 else "repositories",
        )

    if url_to_repo > 0:
        log.info(
            "  %s•%s %d %s from 'url' to 'repo' key",
            Fore.BLUE,
            Style.RESET_ALL,
            url_to_repo,
            "repository" if url_to_repo == 1 else "repositories",
        )

    if sections != _sorted_sections(sections, base_dirs):
        log.info(
            "  %s•%s Directories will be sorted alphabetically",
            Fore.BLUE,
            Style.RESET_ALL,
        )

    # Check if any repos need sorting
    for directory, repos in sections:
        if isinstance(repos, dict) and list(repos.keys()) != sorted(repos.keys()):
            log.info(
                "  %s•%s Repositories in %s%s%s will be sorted alphabetically",
                Fore.BLUE,
                Style.RESET_ALL,
                Fore.MAGENTA,
                directory,
                Style.RESET_ALL,
            )
            break

    report_notes()

    if write:
        # Save formatted config
        try:
            with writing_config(config_file_path):
                # A dict is written with its roots sorted by their spelling.
                save_config_items(config_file_path, formatted_sections)
            log.info(
                "%s✓%s Successfully formatted %s%s%s",
                Fore.GREEN,
                Style.RESET_ALL,
                Fore.BLUE,
                display_config_path,
                Style.RESET_ALL,
            )
        except VCSPullError as error:
            log.error("%s", error)  # noqa: TRY400
            return False
    else:
        log.info(
            "\n%s→%s Run with %s--write%s to apply these formatting changes.",
            Fore.YELLOW,
            Style.RESET_ALL,
            Fore.CYAN,
            Style.RESET_ALL,
        )

    return True


def format_config_file(
    config_file_path_str: str | None,
    write: bool,
    format_all: bool = False,
    *,
    merge_roots: bool = True,
    style: ConfigStyle | None = None,
    include_project: bool = True,
) -> int:
    """Format vcspull configuration file(s).

    Parameters
    ----------
    config_file_path_str : str | None
        Path to config file, or None to use default
    write : bool
        Whether to write changes back to file
    format_all : bool
        If True, format all discovered config files
    merge_roots : bool
        Merge duplicate workspace roots when True (default)
    style : ConfigStyle | None
        Optional target output style for repository entries
    include_project : bool
        Include ``.vcspull.*`` files found above the working directory.

    Returns
    -------
    int
        Zero when every target file succeeds, one on discovery or validation
        errors.

    Raises
    ------
    vcspull.exc.MultipleConfigError
        When both home files exist and *config_file_path_str* does not say which.
    """
    if format_all:
        cwd = pathlib.Path.cwd()
        sources = scopes.resolve_sources(cwd=cwd, include_project=include_project)

        if not sources:
            log.error(
                "%s✗%s No configuration files found.",
                Fore.RED,
                Style.RESET_ALL,
            )
            return 1

        active_sources = [
            source
            for source in sources
            if source.scope != "project"
            or project_config_contained(source.path, cwd=cwd, explicit=False)
        ]
        if not active_sources:
            return 0

        log.info(
            "%si%s Found %s%d%s configuration %s to format:",
            Fore.CYAN,
            Style.RESET_ALL,
            Fore.YELLOW,
            len(active_sources),
            Style.RESET_ALL,
            "file" if len(active_sources) == 1 else "files",
        )

        for source in active_sources:
            display_config_file = str(PrivatePath(source.path))
            log.info(
                "  %s•%s %s%s%s",
                Fore.BLUE,
                Style.RESET_ALL,
                Fore.CYAN,
                display_config_file,
                Style.RESET_ALL,
            )

        log.info("")  # Empty line for readability

        success_count = 0
        for source in active_sources:
            if format_single_config(
                source.path,
                write,
                merge_roots=merge_roots,
                style=style,
                explicit=False,
                scope=t.cast("ScopeLabel", source.scope),
            ):
                success_count += 1

        # Summary
        if success_count == len(active_sources):
            log.info(
                "\n%s✓%s All %d configuration files processed successfully.",
                Fore.GREEN,
                Style.RESET_ALL,
                len(active_sources),
            )
        else:
            log.info(
                "\n%si%s Processed %d/%d configuration files successfully.",
                Fore.CYAN,
                Style.RESET_ALL,
                success_count,
                len(active_sources),
            )
        return int(success_count != len(active_sources))
    else:
        # Format single config file
        if config_file_path_str:
            config_file_path = normalize_config_file_path(
                pathlib.Path(config_file_path_str)
            )
        elif default_file := find_default_config_file(pathlib.Path.cwd()):
            config_file_path = default_file
        else:
            log.error(
                "%s✗%s No configuration file found at ~/.vcspull.yaml or "
                "./.vcspull.yaml, or in ~/.config/vcspull/. Name one with --file.",
                Fore.RED,
                Style.RESET_ALL,
            )
            return 1

        return int(
            not format_single_config(
                config_file_path,
                write,
                merge_roots=merge_roots,
                style=style,
                explicit=bool(config_file_path_str),
            )
        )
