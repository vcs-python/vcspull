"""Configuration scope introspection for vcspull."""

from __future__ import annotations

import collections.abc
import logging
import pathlib
import typing as t

import yaml

from vcspull import exc
from vcspull._internal import scopes
from vcspull._internal.private_path import PrivatePath
from vcspull.config import (
    _project_limit,
    _project_skip_reason,
    _project_symlink_escapes,
    _Skip,
    extract_repos,
    handle_notices,
    holder_lines,
    mark_skipped_repos,
    merge_duplicate_workspace_roots,
    read_config,
    warn_repeated_keys,
)
from vcspull.validator import is_valid_config, misplaced_conditions

from ._output import OutputFormatter, repo_label

if t.TYPE_CHECKING:
    import argparse

    from vcspull._internal.machine import Machine
    from vcspull.types import ConfigDict

log = logging.getLogger(__name__)

emit_text = OutputFormatter().emit_text


def create_config_subparser(
    parser: argparse.ArgumentParser,
    scope_parent: argparse.ArgumentParser,
) -> None:
    """Create ``vcspull config`` argument subparser.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        The ``config`` command parser.
    scope_parent : argparse.ArgumentParser
        Shared parent carrying ``--no-project``, so it parses after ``ls`` as
        well as before ``config``.
    """
    subparsers = parser.add_subparsers(dest="config_command")
    subparsers.add_parser(
        "ls",
        help="list the configuration scopes in effect",
        parents=[scope_parent],
    )


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    """Return *count* with a correctly inflected noun.

    Examples
    --------
    >>> _plural(1, "repo")
    '1 repo'
    >>> _plural(0, "repo")
    '0 repos'
    >>> _plural(2, "repository", "repositories")
    '2 repositories'
    """
    return f"{count} {singular if count == 1 else plural or singular + 's'}"


def _note(
    declared: int,
    effective: int,
    *,
    skipped: int = 0,
    skip_reason: str | None = None,
    unmet: str | None = None,
) -> str:
    """Return the parenthetical explaining why a file's count is not its whole.

    Examples
    --------
    >>> _note(2, 2)
    ''
    >>> _note(2, 1)
    ' (1 overridden)'
    >>> _note(4, 1, skipped=2)
    ' (1 overridden, 2 skipped here)'
    >>> _note(2, 0, skip_reason="outside directory")
    ' (outside directory, skipped)'
    >>> _note(2, 0, skipped=2, unmet="env CI is not set")
    ' (skipped here: env CI is not set)'
    """
    if skip_reason:
        return f" ({skip_reason}, skipped)"
    if unmet:
        return f" (skipped here: {unmet})"
    counts = {
        "overridden": declared - effective - skipped,
        "skipped here": skipped,
    }
    parts = [f"{count} {label}" for label, count in counts.items() if count]
    return f" ({', '.join(parts)})" if parts else ""


def _declared_repos(
    path: pathlib.Path,
    cwd: pathlib.Path,
    unknown_homes: list[str],
) -> list[ConfigDict]:
    """Return every repository a single file declares.

    A workspace root in the home of an unknown user is added to *unknown_homes*.
    """
    try:
        reader = read_config(path)
        content, duplicates, items = (
            reader.content,
            reader.duplicate_sections,
            reader.top_level_items,
        )
        if duplicates:
            content, *_ = merge_duplicate_workspace_roots(content, duplicates)
        if misplaced_conditions(items or content.items()) or not is_valid_config(
            content
        ):
            log.warning("could not read %s", PrivatePath(path))
            return []
        warn_repeated_keys(path)
        repos = extract_repos(content, cwd=cwd)
    except exc.UnknownHomeError as error:
        unknown_homes.append(f"{PrivatePath(path)}: {error}")
        log.warning("could not read %s", PrivatePath(path))
        return []
    except (
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        NotImplementedError,
        yaml.YAMLError,
        exc.VCSPullError,
    ):
        log.warning("could not read %s", PrivatePath(path))
        return []
    if reader.condition:
        for repo in repos:
            repo["file_if"] = reader.condition["if"]
    return repos


_AUDIT_SECTIONS = (
    ("shared", "shared handles (a term selects every entry listed):"),
    ("kept", "aliases kept because a project file redefines the entry:"),
    ("ignored", "project aliases ignored because the entry keeps another alias:"),
    ("lost", "aliases lost because a nearer file replaced the entry:"),
    (
        "dropped",
        (
            "aliases dropped because a repeated workspace section defines the "
            "entry again (the first definition is kept):"
        ),
    ),
    ("ungrouped", "groups lost because a nearer file states other groups:"),
)


def _print_handle_audit(
    sources: collections.abc.Sequence[scopes.ConfigSource],
    *,
    cwd: pathlib.Path,
    skipped_paths: set[pathlib.Path],
    machine: Machine | None,
) -> None:
    """Print every handle notice of the merge, grouped by kind."""
    try:
        notices = handle_notices(
            [source.path for source in sources],
            cwd=cwd,
            gate=lambda path, _repos: path not in skipped_paths,
            scope_labels={source.path: source.scope for source in sources},
            machine=machine,
        )
    except (OSError, TypeError, ValueError, yaml.YAMLError, exc.VCSPullError) as error:
        emit_text(f"\nhandles not checked: {' '.join(str(error).split())}")
        return
    for kind, heading in _AUDIT_SECTIONS:
        section = [notice for notice in notices if notice.kind == kind]
        if not section:
            continue
        emit_text(f"\n{heading}")
        for notice in section:
            emit_text(f"  {notice.summary}")
            for line in holder_lines(notice.holders):
                emit_text(f"    {line}")


def config_ls(
    *,
    include_project: bool = True,
    cwd: pathlib.Path | None = None,
) -> None:
    """Print the configuration scopes in effect, weakest first.

    Each row is a file, its scope, and how many repositories it declares. A
    file whose entries are overridden by a nearer one says so, and a project
    file whose destinations resolve outside its directory is shown as skipped
    rather than omitted — this is the command you reach for when a project file
    did not join the stack.

    Parameters
    ----------
    include_project : bool
        Set ``False`` to show the stack as ``--no-project`` resolves it.
    cwd : pathlib.Path, optional
        Working directory. Defaults to :meth:`pathlib.Path.cwd`.

    Raises
    ------
    vcspull.exc.VCSPullError
        After the report, when a file has a workspace root in the home of an
        unknown user.
    """
    cwd = cwd or pathlib.Path.cwd()
    sources = scopes.resolve_sources(cwd=cwd, include_project=include_project)

    if not sources:
        emit_text("no configuration files found")
        return

    rows: list[tuple[str, str, int, int, _Skip | None, str | None]] = []
    skipped_here: dict[tuple[str, str], list[str]] = {}
    winner: dict[pathlib.Path, int] = {}
    skipped_paths: set[pathlib.Path] = set()
    unknown_homes: list[str] = []
    machine: Machine | None = None

    for index, source in enumerate(sources):
        skip = _project_skip_reason(source, cwd=cwd)
        declared = (
            []
            if _project_symlink_escapes(source)
            else _declared_repos(source.path, cwd, unknown_homes)
        )
        declared, machine = mark_skipped_repos(declared, machine, file=source.path)
        here = [repo for repo in declared if "skip_reason" not in repo]
        path = str(PrivatePath(source.path))
        of_file = [repo["skip_reason"] for repo in declared if "skipped_file" in repo]
        rows.append(
            (
                source.scope,
                path,
                len(declared),
                len(declared) - len(here),
                skip,
                next(iter(of_file), None),
            ),
        )
        if skip is not None:
            skipped_paths.add(source.path)
            continue
        for repo in here:
            winner[pathlib.Path(repo["path"]).parent / repo["name"]] = index
        for repo in declared:
            if "skip_reason" in repo and not of_file:
                skipped_here.setdefault((path, repo["skip_reason"]), []).append(
                    repo_label(str(PrivatePath(repo["path"])), repo.get("alias"))
                )

    scope_width = max(len(scope) for scope, *_ in rows)
    path_width = max(len(path) for _, path, *_ in rows)

    for index, (scope, path, declared_count, skipped, skip, unmet) in enumerate(rows):
        effective = sum(1 for owner in winner.values() if owner == index)
        count = _plural(declared_count, "repo") + _note(
            declared_count,
            effective,
            skipped=skipped,
            skip_reason=skip.reason if skip else None,
            unmet=unmet,
        )
        emit_text(f"{scope:<{scope_width}}  {path:<{path_width}}  {count}")

    emit_text(f"\n{_plural(len(winner), 'repository', 'repositories')} in effect.")
    if skipped_here:
        emit_text(
            "\ndefinitions skipped here (one that applies is used, if there is one):"
        )
    for (path, reason), names in skipped_here.items():
        emit_text(f"  {', '.join(names)} in {path}: {reason}")
    _print_handle_audit(sources, cwd=cwd, skipped_paths=skipped_paths, machine=machine)
    for reason in dict.fromkeys(skip.reason for *_, skip, _unmet in rows if skip):
        verb, what = _project_limit(_Skip(reason))
        emit_text(
            f"Skipped project configs {verb} {what}; "
            "pass '-f FILE' or link them in user config."
        )
    if unknown_homes:
        raise exc.VCSPullError("; ".join(unknown_homes))
