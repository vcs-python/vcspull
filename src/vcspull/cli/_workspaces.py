"""Workspace and group selection helpers for vcspull CLI."""

from __future__ import annotations

import fnmatch
import pathlib
import typing as t

from vcspull import exc
from vcspull._internal import scopes
from vcspull._internal.private_path import PrivatePath
from vcspull.config import (
    canonicalize_workspace_path,
    filter_by_group,
    filter_repos,
    unique_repos,
    workspace_root_label,
)
from vcspull.util import expand_user, write_stderr

from ._output import repo_label

if t.TYPE_CHECKING:
    import argparse
    from collections.abc import Sequence

    from vcspull.config import GroupNames
    from vcspull.types import ConfigDict

    from ._colors import Colors
    from ._output import OutputFormatter


#: Help for the terms that ``sync``, ``status``, ``list``, and ``worktree`` take.
TERMS_HELP = (
    "terms: names, aliases, paths, or URLs of repos; accepts globs / "
    "fnmatch(3). A term that names an alias selects every repo that answers to it"
)

#: How many workspace roots the error about an unknown one lists.
_ROOTS_SHOWN = 10

NO_REPOS_FOR_TERM_MSG = 'No repo found in config(s) for "{name}"'


def is_path_term(term: str) -> bool:
    """Return whether *term* selects by path, not by name or URL."""
    return term in {".", ".."} or term.startswith(("./", "../", "/", "~", "$HOME"))


def select_repos(
    repos: list[ConfigDict],
    terms: Sequence[str] = (),
    *,
    groups: GroupNames = (),
    workspace_root: str | None = None,
) -> tuple[list[ConfigDict], list[str]]:
    """Return the *repos* that a command is asked for, and terms that match none.

    An unknown group or workspace root is an error, and *terms* count as unmatched
    if they match only outside of them.

    Examples
    --------
    >>> repos = [
    ...     {"name": "flask", "path": "/c/flask", "workspace_root": "/c/"},
    ...     {"name": "click", "path": "/d/click", "workspace_root": "/d/"},
    ... ]
    >>> found, unmatched = select_repos(repos, ["*k", "click"], workspace_root="/c/")
    >>> [repo["name"] for repo in found], unmatched
    (['flask'], ['click'])
    >>> select_repos(repos, workspace_root="/e/")
    Traceback (most recent call last):
        ...
    vcspull.exc.VCSPullError: No workspace root matches '/e/'. The roots are: /c/, /d/
    """
    kept = {id(repo) for repo in filter_by_workspace(repos, workspace_root)}
    found = [repo for repo in filter_by_group(repos, groups) if id(repo) in kept]
    return select_by_terms(found, terms) if terms else (found, [])


def narrow_repos(
    repos: list[ConfigDict], *, groups: GroupNames, workspace_root: str | None
) -> list[ConfigDict]:
    """Return the *repos* that ``--group`` and ``--workspace`` leave.

    That is none for an unknown name, which the command reports once it selects.

    Examples
    --------
    >>> narrow_repos([{"name": "flask"}], groups=["web"], workspace_root=None)
    []
    """
    try:
        return select_repos(repos, groups=groups, workspace_root=workspace_root)[0]
    except exc.VCSPullError:
        return []


def select_by_terms(
    repos: list[ConfigDict], terms: Sequence[str]
) -> tuple[list[ConfigDict], list[str]]:
    """Return the *repos* that match any term, and the terms that match none.

    Examples
    --------
    >>> repos = [{"name": "flask", "path": "/code/flask", "url": "git+https://e.com/f"}]
    >>> for term in ("fl*", "/code/flask", "/code", "git+https://e.com/*", "click"):
    ...     found, unmatched = select_by_terms(repos, [term])
    ...     print([repo["name"] for repo in found], unmatched)
    ['flask'] []
    ['flask'] []
    ['flask'] []
    ['flask'] []
    [] ['click']
    """
    found: list[ConfigDict] = []
    unmatched: list[str] = []
    for term in terms:
        if is_path_term(term):
            matches = filter_repos(repos, path=term)
        else:
            is_url = term.startswith(("http", "git", "svn", "hg"))
            # A name may start like a URL, as git and httpx do.
            matches = filter_repos(repos, vcs_url=term if is_url else None, name=term)
        found.extend(matches)
        if not matches:
            unmatched.append(term)
    return unique_repos(found), unmatched


def explain_selection(
    repos: list[ConfigDict],
    unmatched: Sequence[str],
    colors: Colors,
    *,
    groups: GroupNames = (),
    workspace_root: str | None = None,
    config_path: pathlib.Path | None = None,
    include_project: bool = True,
) -> None:
    """Say on standard error which terms select nothing, or that no file is read.

    *repos* are those of the configuration, before the terms select among them.
    """
    if not (
        repos
        or config_path
        or scopes.resolve_sources(
            cwd=pathlib.Path.cwd(), include_project=include_project
        )
    ):
        write_stderr(
            "No configuration file found. Create ~/.vcspull.yaml, or let "
            "'vcspull discover DIR --file ~/.vcspull.yaml' write it.\n"
        )
        return
    for term in unmatched:
        write_stderr(f"{unmatched_term_text(term, colors, groups, workspace_root)}\n")


def unmatched_term_text(
    term: str,
    colors: Colors,
    groups: GroupNames = (),
    workspace_root: str | None = None,
) -> str:
    """Return the line for a term that selects no repository."""
    within = f" in the group {' or '.join(dict.fromkeys(groups))}" if groups else ""
    if workspace_root:
        within += f" in the workspace {workspace_root}"
    return f"{colors.error('✗')} {NO_REPOS_FOR_TERM_MSG.format(name=term)}{within}"


def add_group_argument(parser: argparse.ArgumentParser) -> None:
    """Add the repeatable ``--group`` option to *parser*.

    Examples
    --------
    >>> import argparse
    >>> parser = argparse.ArgumentParser()
    >>> add_group_argument(parser)
    >>> parser.parse_args(["--group", "web", "--group", "docs"]).groups
    ['web', 'docs']
    """
    parser.add_argument(
        "--group",
        action="append",
        default=[],
        dest="groups",
        metavar="NAME",
        help=(
            "only repos in this group ('groups:' key); repeat it to include "
            "more groups. Terms and --workspace narrow the groups further"
        ),
    )


def _normalize_workspace_label(
    workspace_root: str,
    *,
    cwd: pathlib.Path,
    home: pathlib.Path,
) -> str:
    canonical_path = canonicalize_workspace_path(workspace_root, cwd=cwd)
    return workspace_root_label(canonical_path, cwd=cwd, home=home)


def _repo_workspace_label(
    repo: ConfigDict,
    *,
    cwd: pathlib.Path,
    home: pathlib.Path,
) -> str:
    raw_label = repo.get("workspace_root")
    if raw_label:
        return _normalize_workspace_label(str(raw_label), cwd=cwd, home=home)

    repo_path = expand_user(pathlib.Path(repo["path"]))
    return workspace_root_label(repo_path.parent, cwd=cwd, home=home)


def filter_by_workspace(
    repos: list[ConfigDict],
    workspace_root: str | None,
    *,
    cwd: pathlib.Path | None = None,
    home: pathlib.Path | None = None,
) -> list[ConfigDict]:
    """Return the *repos* under a workspace root, or under the roots of a glob.

    Raises
    ------
    vcspull.exc.VCSPullError
        When *repos* has entries, and none is under *workspace_root*.
    """
    if not workspace_root:
        return repos

    cwd = cwd or pathlib.Path.cwd()
    home = home or pathlib.Path.home()

    normalized_filter = _normalize_workspace_label(
        workspace_root,
        cwd=cwd,
        home=home,
    )
    has_glob = any(char in workspace_root for char in "*?[]")

    filtered: list[ConfigDict] = []
    for repo in repos:
        root_label = _repo_workspace_label(repo, cwd=cwd, home=home)
        if has_glob:
            if fnmatch.fnmatch(root_label, workspace_root) or fnmatch.fnmatch(
                root_label,
                normalized_filter,
            ):
                filtered.append(repo)
        elif root_label == normalized_filter:
            filtered.append(repo)
    if repos and not filtered:
        roots = dict.fromkeys(
            _repo_workspace_label(repo, cwd=cwd, home=home) for repo in repos
        )
        shown = ", ".join(list(roots)[:_ROOTS_SHOWN])
        more = f", … and {len(roots) - _ROOTS_SHOWN} more"
        msg = (
            f"No workspace root matches {workspace_root!r}. The roots are: {shown}"
            f"{more if len(roots) > _ROOTS_SHOWN else ''}"
        )
        raise exc.VCSPullError(msg)
    return filtered


def drop_skipped(
    repos: list[ConfigDict],
    formatter: OutputFormatter,
    colors: Colors,
    *,
    quiet: bool = False,
) -> list[ConfigDict]:
    """Return the *repos* that apply here, printing one line per reason for others.

    Several entries that their file skips are counted, not listed: a file for
    another machine can hold any number of them.

    Examples
    --------
    >>> from vcspull.cli._colors import ColorMode, Colors
    >>> from vcspull.cli._output import OutputFormatter
    >>> repo = {"name": "jq", "path": "/c/jq", "skip_reason": "env CI is not set"}
    >>> drop_skipped([repo], OutputFormatter(), Colors(ColorMode.NEVER))
    - skipped /c/jq: env CI is not set
    []
    """
    skipped: dict[tuple[str, pathlib.Path | None], list[str]] = {}
    for repo in repos:
        if "skip_reason" in repo:
            path = str(PrivatePath(repo["path"]))
            cause = repo["skip_reason"], repo.get("skipped_file")
            skipped.setdefault(cause, []).append(repo_label(path, repo.get("alias")))
    if not quiet:
        for (reason, file), paths in skipped.items():
            what = (
                f"{len(paths)} repositories in {PrivatePath(file)}"
                if file is not None and len(paths) > 1
                else ", ".join(paths)
            )
            formatter.emit_text(f"{colors.muted('-')} skipped {what}: {reason}")
    return [repo for repo in repos if "skip_reason" not in repo]
